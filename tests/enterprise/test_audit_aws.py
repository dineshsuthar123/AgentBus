"""Exercise AWS audit custody through offline SDK contracts only."""

from __future__ import annotations

import base64
import json
import sys
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO

import pytest

boto3 = pytest.importorskip("boto3")
pytest.importorskip("cryptography")
pytest.importorskip("psycopg")
pytest.importorskip("psycopg_pool")

from botocore.httpsession import URLLib3Session
from botocore.response import StreamingBody
from botocore.stub import Stubber
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from agentbus.enterprise import audit_aws, audit_merkle_worker, audit_witness_remote
from agentbus.enterprise.audit_archive import canonical_json
from agentbus.enterprise.audit_aws import KmsAuditSigningKey, S3ObjectLockAuditArchive
from agentbus.enterprise.audit_merkle import AuditTreeHead, AuditTreeProposal, leaf_hash, verify_tree_receipt
from agentbus.enterprise.audit_merkle_witness import AuditTreeWitness
from agentbus.enterprise.audit_witness import AnchorChallenge, WitnessLedger, WitnessRegistry, verify_receipt

OWNER = "111122223333"
REGION = "us-east-1"
BUCKET = {"Bucket": "syndra-audit-fixture", "ExpectedBucketOwner": OWNER}
PREFIX = "checkpoint-archive"
VERSION = "s3-disposable-version"
KEY_ID = "12345678-1234-1234-1234-123456789abc"
KEY_ARN = f"arn:aws:kms:{REGION}:{OWNER}:key/{KEY_ID}"
KEY_SPEC = "ECC_NIST_EDWARDS25519"
ALGORITHM = "ED25519_SHA_512"
TENANT, WITNESS = "audit-tenant", "audit-witness"


@pytest.fixture(autouse=True)
def _block_network(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("AWS contract tests must never send a network request")

    monkeypatch.setattr(URLLib3Session, "send", forbidden)


@pytest.fixture
def sdk():
    def make(service):
        return boto3.client(
            service, region_name=REGION,
            aws_access_key_id="stub-access", aws_secret_access_key="stub-secret",
        )

    return make


@pytest.fixture
def retain_until():
    return datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=60)


def _s3_ready(stub):
    stub.add_response("get_bucket_versioning", {"Status": "Enabled"}, BUCKET)
    stub.add_response("get_object_lock_configuration", {
        "ObjectLockConfiguration": {"ObjectLockEnabled": "Enabled"},
    }, BUCKET)


def _s3_address(data):
    return {**BUCKET, "Key": f"{PREFIX}/{sha256(data).hexdigest()}.json"}


def _checksum(data):
    return base64.b64encode(sha256(data).digest()).decode("ascii")


def _s3_put(data, retain_until):
    return {
        **_s3_address(data), "Body": data, "ContentType": "application/json", "IfNoneMatch": "*",
        "ChecksumAlgorithm": "SHA256", "ChecksumSHA256": _checksum(data),
        "ObjectLockMode": "COMPLIANCE", "ObjectLockRetainUntilDate": retain_until,
    }


def _s3_read(stub, data, retain_until, *, latest=False, mode="COMPLIANCE", output=None, version=VERSION, checksum=None):
    address = _s3_address(data)
    if latest:
        stub.add_response("head_object", {"VersionId": VERSION}, address)
    pinned = {**address, "VersionId": VERSION}
    stub.add_response("get_object_retention", {"Retention": {"Mode": mode, "RetainUntilDate": retain_until}}, pinned)
    if mode != "COMPLIANCE":
        return
    body = data if output is None else output
    stub.add_response("get_object", {
        "VersionId": version, "ContentLength": len(body), "ChecksumSHA256": checksum or _checksum(data),
        "Body": StreamingBody(BytesIO(body), len(body)),
    }, {**pinned, "ChecksumMode": "ENABLED"})


def _archive(s3, retain_until):
    return S3ObjectLockAuditArchive(
        bucket=BUCKET["Bucket"], owner=OWNER, region=REGION, prefix=PREFIX, retain_until=retain_until, client=s3,
    )


@pytest.mark.parametrize("existing", (False, True), ids=("new-locked-version", "verified-existing-version"))
def test_s3_writes_only_with_conditional_compliance_and_checks_exact_version(sdk, retain_until, existing):
    data = b'{"fixture":"audit"}'
    s3 = sdk("s3")
    with Stubber(s3) as stub:
        _s3_ready(stub)
        if existing:
            stub.add_client_error("put_object", "PreconditionFailed", http_status_code=412,
                                  expected_params=_s3_put(data, retain_until))
        else:
            stub.add_response("put_object", {"VersionId": VERSION, "ChecksumSHA256": _checksum(data)},
                              _s3_put(data, retain_until))
        _s3_read(stub, data, retain_until, latest=existing)
        _s3_read(stub, data, retain_until, latest=True)
        archive = _archive(s3, retain_until)
        assert archive.write(data) == sha256(data).hexdigest()
        assert archive.read(sha256(data).hexdigest()) == data
        stub.assert_no_pending_responses()


@pytest.mark.parametrize(("response", "error"), [
    ({"Status": "Suspended"}, "enabled bucket versioning"),
    ({"Status": "Enabled"}, "enabled Object Lock"),
])
def test_s3_requires_enabled_versioning_and_object_lock(sdk, retain_until, response, error):
    s3 = sdk("s3")
    with Stubber(s3) as stub:
        stub.add_response("get_bucket_versioning", response, BUCKET)
        if response["Status"] == "Enabled":
            stub.add_response("get_object_lock_configuration", {"ObjectLockConfiguration": {}}, BUCKET)
        with pytest.raises(ValueError, match=error):
            _archive(s3, retain_until)
        stub.assert_no_pending_responses()


@pytest.mark.parametrize(("mode", "version", "body", "checksum", "error"), [
    ("GOVERNANCE", VERSION, None, None, "compliance retention"),
    ("COMPLIANCE", "another-version", None, None, "version, checksum or length"),
    ("COMPLIANCE", VERSION, None, "mismatched-checksum", "version, checksum or length"),
    ("COMPLIANCE", VERSION, b"tamper", None, "content failed digest"),
])
def test_s3_rejects_existing_address_without_matching_custody(sdk, retain_until, mode, version, body, checksum, error):
    data = b"record"
    s3 = sdk("s3")
    with Stubber(s3) as stub:
        _s3_ready(stub)
        stub.add_client_error("put_object", "PreconditionFailed", http_status_code=412,
                              expected_params=_s3_put(data, retain_until))
        _s3_read(stub, data, retain_until, latest=True, mode=mode, output=body, version=version, checksum=checksum)
        with pytest.raises(ValueError, match=error):
            _archive(s3, retain_until).write(data)
        stub.assert_no_pending_responses()


@pytest.mark.parametrize(("retention", "version", "error"), [
    (None, "null", "concrete object version"),
    (timedelta(seconds=1), VERSION, "compliance retention"),
])
def test_s3_rejects_null_version_or_insufficient_retention(sdk, retain_until, retention, version, error):
    s3, data = sdk("s3"), b"record"
    with Stubber(s3) as stub:
        _s3_ready(stub)
        address = _s3_address(data)
        stub.add_response("head_object", {"VersionId": version}, address)
        if retention:
            stub.add_response("get_object_retention", {
                "Retention": {"Mode": "COMPLIANCE", "RetainUntilDate": retain_until - retention},
            }, {**address, "VersionId": version})
        with pytest.raises(ValueError, match=error):
            _archive(s3, retain_until).read(sha256(data).hexdigest())
        stub.assert_no_pending_responses()


@pytest.mark.parametrize(("status", "code"), [(403, "AccessDenied"), (409, "ConditionalRequestConflict")])
def test_s3_permission_and_concurrency_errors_do_not_return_a_digest(sdk, retain_until, status, code):
    s3, data = sdk("s3"), b"record"
    with Stubber(s3) as stub:
        _s3_ready(stub)
        stub.add_client_error("put_object", code, http_status_code=status, expected_params=_s3_put(data, retain_until))
        with pytest.raises(OSError, match="AWS audit custody operation unavailable"):
            _archive(s3, retain_until).write(data)
        stub.assert_no_pending_responses()


def _kms_description(stub, **extra):
    stub.add_response("describe_key", {"KeyMetadata": {
        "Arn": KEY_ARN, "KeyId": KEY_ID, "Origin": "AWS_KMS", "Enabled": True, "KeyState": "Enabled",
        "KeyManager": "CUSTOMER", "KeySpec": KEY_SPEC, "KeyUsage": "SIGN_VERIFY", "SigningAlgorithms": [ALGORITHM],
        **extra,
    }}, {"KeyId": KEY_ARN})


def _kms_public(stub, key):
    stub.add_response("get_public_key", {
        "KeyId": KEY_ARN, "PublicKey": key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo),
        "KeySpec": KEY_SPEC, "KeyUsage": "SIGN_VERIFY", "SigningAlgorithms": [ALGORITHM],
    }, {"KeyId": KEY_ARN})


def _sign_params(message):
    return {"KeyId": KEY_ARN, "Message": message, "MessageType": "RAW", "SigningAlgorithm": ALGORITHM}


@pytest.mark.parametrize("response", [{"KeyState": "PendingDeletion"}, {"Origin": "EXTERNAL"}, {"KeySpec": "ECC_NIST_P256"}])
def test_kms_rejects_unprotected_key_metadata(sdk, response):
    kms = sdk("kms")
    with Stubber(kms) as stub:
        _kms_description(stub, **response)
        with pytest.raises(ValueError, match="key metadata"):
            KmsAuditSigningKey(KEY_ARN, client=kms)
        stub.assert_no_pending_responses()
    with pytest.raises(ValueError, match="immutable KMS key ARN"):
        KmsAuditSigningKey(f"arn:aws:kms:{REGION}:{OWNER}:alias/changeable", client=kms)


def test_kms_invalid_or_unavailable_signatures_do_not_advance_witness(sdk, tmp_path):
    kms, key = sdk("kms"), Ed25519PrivateKey.generate()
    registry = WitnessRegistry.from_keys({TENANT: {WITNESS: key.public_key()}})
    challenge = AnchorChallenge(tenant_id=TENANT, sequence=1, digest="a" * 64)
    with Stubber(kms) as stub:
        _kms_description(stub)
        _kms_public(stub, key)
        signer = KmsAuditSigningKey(KEY_ARN, client=kms)
        with pytest.raises(ValueError, match="current registered signing key"):
            WitnessLedger(tmp_path / "wrong.sqlite", signer, TENANT, WITNESS, WitnessRegistry.from_keys({
                TENANT: {WITNESS: Ed25519PrivateKey.generate().public_key()},
            }))
        ledger = WitnessLedger(tmp_path / "witness.sqlite", signer, TENANT, WITNESS, registry)
        stub.add_response("sign", {
            "KeyId": KEY_ARN, "SigningAlgorithm": ALGORITHM, "Signature": key.sign(b"different message"),
        })
        with pytest.raises(OSError, match="independent verification"):
            ledger.append(challenge)
        assert ledger.checkpoint() is None
        stub.add_client_error("sign", "DisabledException", http_status_code=400)
        with pytest.raises(OSError, match="AWS audit custody operation unavailable"):
            ledger.append(challenge)
        assert ledger.checkpoint() is None
        stub.assert_no_pending_responses()


def test_kms_receipts_and_s3_verify_archive_cli_use_existing_trust_contract(
    sdk, tmp_path, monkeypatch, capsys, retain_until,
):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 1, 1, tzinfo=tz)

    monkeypatch.setattr("agentbus.enterprise.audit_witness.datetime", FixedClock)
    monkeypatch.setattr("agentbus.enterprise.audit_merkle_witness.datetime", FixedClock)
    event = {
        "tenant_id": TENANT, "sequence": 1, "actor_id": "fixture-actor", "kind": "fixture.write",
        "target_id": "fixture-record", "details": {}, "previous_digest": "", "created_at": "2026-01-01T00:00:00+00:00",
    }
    event["digest"] = sha256(canonical_json(event)).hexdigest()
    challenge = AnchorChallenge(tenant_id=TENANT, sequence=1, digest=event["digest"])
    proposal = AuditTreeProposal(
        head=AuditTreeHead(
            tenant_id=TENANT, witness_stream=WITNESS, tree_size=1, last_digest=event["digest"],
            root=leaf_hash(TENANT, 1, event["digest"]).hex(),
        ),
        previous_size=0, consistency=[], last_inclusion=[],
    )
    key = Ed25519PrivateKey.generate()
    registry = WitnessRegistry.from_keys({TENANT: {WITNESS: key.public_key()}})
    published = {"witness_id": WITNESS, "signed_at": "2026-01-01T00:00:00Z"}
    anchor_message = b"syndra.audit.anchor.ed25519.v1\x00" + sha256(canonical_json({
        **challenge.model_dump(mode="json"), **published, "previous_sequence": None, "previous_digest": None,
    })).digest()
    tree_message = b"syndra.audit.tree.ed25519.v2\x00" + sha256(canonical_json({
        **proposal.head.model_dump(mode="json"), **published,
    })).digest()
    kms = sdk("kms")
    with Stubber(kms) as stub:
        _kms_description(stub)
        _kms_public(stub, key)
        for message in (anchor_message, tree_message):
            stub.add_response("sign", {
                "KeyId": KEY_ARN, "SigningAlgorithm": ALGORITHM, "Signature": key.sign(message),
            }, _sign_params(message))
        signer = KmsAuditSigningKey(KEY_ARN, client=kms)
        ledger = WitnessLedger(tmp_path / "protected-witness.sqlite", signer, TENANT, WITNESS, registry)
        tree = AuditTreeWitness(ledger)
        anchor, receipt = ledger.append(challenge), tree.append(proposal)
        assert verify_receipt(anchor, registry.verification_keys)
        assert verify_tree_receipt(receipt, registry, stream=WITNESS)
        assert ledger.append(challenge) == anchor
        assert tree.append(proposal) == receipt
        stub.assert_no_pending_responses()

    data = canonical_json({
        "version": 2, "previous": None, "events": [event], "proposal": proposal.model_dump(mode="json"),
        "receipt": receipt.model_dump(mode="json"),
    })
    digest = sha256(data).hexdigest()
    registry_file = tmp_path / "registry.json"
    registry_file.write_bytes(canonical_json([entry.model_dump(mode="json") for entry in registry.registrations.values()]))
    s3 = sdk("s3")
    monkeypatch.setattr(audit_aws, "_client", lambda service, region: s3)
    monkeypatch.setattr(sys, "argv", [
        "checkpoint-worker", "verify-archive", "--tenant", TENANT, "--witness-id", WITNESS,
        "--registry", str(registry_file), "--digest", digest, "--archive-s3-bucket", BUCKET["Bucket"],
        "--archive-s3-owner", OWNER, "--archive-s3-region", REGION, "--archive-s3-prefix", PREFIX,
        "--archive-s3-retain-until", retain_until.isoformat(),
    ])
    with Stubber(s3) as stub:
        _s3_ready(stub)
        _s3_read(stub, data, retain_until, latest=True)
        audit_merkle_worker.main()
        assert json.loads(capsys.readouterr().out) == {"verified": True, "tree_size": 1, "events": 1}
        stub.assert_no_pending_responses()

def test_kms_witness_cli_requires_explicit_custody_and_started_with_pinned_key(sdk, tmp_path, monkeypatch):
    key = Ed25519PrivateKey.generate()
    registry = WitnessRegistry.from_keys({TENANT: {WITNESS: key.public_key()}})
    registry_path = tmp_path / "registry.json"
    registry_path.write_bytes(canonical_json([entry.model_dump(mode="json") for entry in registry.registrations.values()]))
    kms = sdk("kms")
    monkeypatch.setattr(audit_aws, "_client", lambda service, region: kms)
    monkeypatch.setenv(audit_witness_remote.APPEND_TOKEN_ENV, "fixture-publish-token".ljust(32, "a"))
    monkeypatch.setenv(audit_witness_remote.READ_TOKEN_ENV, "fixture-read-token".ljust(32, "b"))
    starts = []
    monkeypatch.setattr(audit_witness_remote.uvicorn, "run", lambda app, **options: starts.append(app))
    args = [
        "audit-witness", "serve", "--tenant", TENANT, "--witness-id", WITNESS,
        "--registry", str(registry_path), "--ledger", str(tmp_path / "witness.sqlite"),
        "--certificate", "fixture-certificate.pem", "--tls-key", "fixture-tls-key.pem",
        "--kms-key-arn", KEY_ARN,
    ]
    monkeypatch.setattr(sys, "argv", args + ["--private-key", "fixture-private-key.pem"])
    with pytest.raises(SystemExit) as conflict:
        audit_witness_remote.main()
    assert conflict.value.code == 2
    assert not starts
    with Stubber(kms) as stub:
        _kms_description(stub, KeyState="Disabled")
        monkeypatch.setattr(sys, "argv", args)
        with pytest.raises(SystemExit) as unavailable:
            audit_witness_remote.main()
        assert unavailable.value.code == 1
        assert not starts
        _kms_description(stub)
        _kms_public(stub, key)
        audit_witness_remote.main()
        assert len(starts) == 1
        stub.assert_no_pending_responses()
