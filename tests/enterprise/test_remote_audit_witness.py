"""Audit witness qualification with independent loopback HTTPS and PostgreSQL."""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from secrets import token_urlsafe

import pytest

anyio = pytest.importorskip("anyio")
httpx = pytest.importorskip("httpx")
pytest.importorskip("cryptography")
pytest.importorskip("fastapi")
pytest.importorskip("psycopg")
pytest.importorskip("psycopg_pool")
pytest.importorskip("uvicorn")

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from agentbus.enterprise.audit_witness import (
    AnchorChallenge, AnchorReceipt, WitnessLedger, WitnessRegistration, WitnessRegistry, load_witness_registry,
)
from agentbus.enterprise.audit_witness_remote import (
    APPEND_TOKEN_ENV, READ_TOKEN_ENV, ROUTE, RemoteWitness, WitnessError, compare_local_checkpoint,
)

from test_retention import audit_history, WITNESS_ID
from test_control_plane import client, network_app, success


def _pem(key) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


def _registration(tenant, witness_id, key, *, status="active", stream_id=None):
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return WitnessRegistration(
        tenant_id=tenant, witness_id=witness_id, public_key=base64.b64encode(raw).decode("ascii"),
        status=status, stream_id=stream_id,
    )


def _registry(path, *entries) -> WitnessRegistry:
    path.write_text(json.dumps([entry.model_dump(mode="json") for entry in entries]), encoding="utf-8")
    return load_witness_registry(path)


@pytest.fixture
def tls_material(tmp_path):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Disposable audit witness")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_file, key_file = tmp_path / "witness-tls.pem", tmp_path / "witness-tls-key.pem"
    cert_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(_pem(key))
    return cert_file, key_file


@contextmanager
def _witness(tmp_path, tls_material, *, tenant, witness_id, key_file, registry_path, database):
    certificate, tls_key = tls_material
    publisher, reader = token_urlsafe(32), token_urlsafe(32)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    args = [
        sys.executable, "-m", "agentbus.enterprise.audit_witness_remote", "serve",
        "--tenant", tenant, "--witness-id", witness_id, "--registry", str(registry_path),
        "--ledger", str(database), "--private-key", str(key_file),
        "--certificate", str(certificate), "--tls-key", str(tls_key), "--port", str(port),
    ]
    env = {**os.environ, APPEND_TOKEN_ENV: publisher, READ_TOKEN_ENV: reader}
    origin = f"https://127.0.0.1:{port}"
    verify = ssl.create_default_context(cafile=str(certificate))
    with (tmp_path / f"witness-process-{port}.log").open("wb") as log:
        process = subprocess.Popen(
            args, env=env, stdout=log, stderr=log, close_fds=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            with httpx.Client(verify=verify, trust_env=False, timeout=1.0) as http:
                deadline = time.monotonic() + 12
                while time.monotonic() < deadline and process.poll() is None:
                    try:
                        response = http.get(origin + ROUTE + "/head", headers={"Authorization": "Bearer " + reader})
                    except httpx.TransportError:
                        time.sleep(0.05)
                        continue
                    if response.status_code in (200, 404):
                        break
                    time.sleep(0.05)
                else:
                    raise AssertionError("Independent HTTPS witness failed to start")
            yield origin, publisher, reader
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


def test_remote_witness_preserves_checkpoint_history_across_rotation_and_detects_rollback(tmp_path, tls_material):
    tenant = "qual-audit"
    original_id, next_id = "records-v1", "records-v2"
    first_key, next_key = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    original_file, next_file = tmp_path / "first.pem", tmp_path / "next.pem"
    original_file.write_bytes(_pem(first_key))
    next_file.write_bytes(_pem(next_key))
    path, ledger = tmp_path / "registry.json", tmp_path / "checkpoints.sqlite3"
    original_entry = _registration(tenant, original_id, first_key)
    original = _registry(path, original_entry)
    certificate, _ = tls_material
    first = AnchorChallenge(tenant_id=tenant, sequence=10, digest="1" * 64)
    second = AnchorChallenge(tenant_id=tenant, sequence=15, digest="2" * 64)
    third = AnchorChallenge(tenant_id=tenant, sequence=20, digest="3" * 64)

    with _witness(tmp_path, tls_material, tenant=tenant, witness_id=original_id, key_file=original_file,
                  registry_path=path, database=ledger) as (origin, publisher, reader):
        writer = RemoteWitness(origin, tenant, original_id, original, token=publisher, ca_file=certificate)
        verifier = RemoteWitness(origin, tenant, original_id, original, token=reader, ca_file=certificate)
        first_receipt = anyio.run(writer.publish, first)
        second_receipt = anyio.run(writer.publish, second)
        assert anyio.run(writer.publish, first) == first_receipt
        assert anyio.run(verifier.head) == second_receipt
        assert second_receipt.previous_digest == first_receipt.digest
        with pytest.raises(WitnessError, match="HTTP 409"):
            anyio.run(writer.publish, second.model_copy(update={"digest": "4" * 64}))
        with pytest.raises(WitnessError, match="HTTP 401"):
            anyio.run(verifier.publish, third)
        with pytest.raises(WitnessError, match="HTTP 401"):
            anyio.run(writer.head)
        untrusted_tls = RemoteWitness(origin, tenant, original_id, original, token=reader)
        with pytest.raises(WitnessError, match="could not be established"):
            anyio.run(untrusted_tls.head)
        verify = ssl.create_default_context(cafile=str(certificate))
        with httpx.Client(verify=verify, trust_env=False, timeout=3) as http:
            headers = {"Authorization": "Bearer " + publisher}
            cross_tenant = {**first.model_dump(), "tenant_id": "different-tenant"}
            assert http.post(origin + ROUTE, json=cross_tenant, headers=headers).status_code == 404
            assert http.post(origin + ROUTE, content=b"x" * 4097,
                             headers={**headers, "Content-Type": "application/json"}).status_code == 413

    restored = tmp_path / "older-backup.sqlite3"
    shutil.copy2(ledger, restored)
    retired = original_entry.model_copy(update={"status": "retired"})
    next_entry = _registration(tenant, next_id, next_key, stream_id=original_id)
    rotated = _registry(path, retired, next_entry)
    with _witness(tmp_path, tls_material, tenant=tenant, witness_id=next_id, key_file=next_file,
                  registry_path=path, database=ledger) as (origin, publisher, reader):
        writer = RemoteWitness(origin, tenant, next_id, rotated, token=publisher, ca_file=certificate)
        verifier = RemoteWitness(origin, tenant, original_id, rotated, token=reader, ca_file=certificate)
        new_receipt = anyio.run(writer.publish, third)
        assert new_receipt.witness_id == next_id
        assert (new_receipt.previous_sequence, new_receipt.previous_digest) == (15, second_receipt.digest)
        assert anyio.run(writer.publish, first) == first_receipt
        assert anyio.run(lambda: verifier.head(trusted_floor=first_receipt)) == new_receipt
        compare_local_checkpoint(third, new_receipt)
        with pytest.raises(WitnessError, match="behind the independent witness"):
            compare_local_checkpoint(second, new_receipt)
        with pytest.raises(WitnessError, match="digest conflicts"):
            compare_local_checkpoint(third.model_copy(update={"digest": "4" * 64}), new_receipt)
        revoked = WitnessRegistry((retired.model_copy(update={"status": "revoked"}), next_entry))
        after_revocation = RemoteWitness(origin, tenant, next_id, revoked, token=reader, ca_file=certificate)
        assert anyio.run(after_revocation.head) == new_receipt
        with pytest.raises(WitnessError, match="untrusted receipt"):
            anyio.run(after_revocation.checkpoint, first.sequence)

    with pytest.raises(ValueError, match="omits a previously bound key"):
        WitnessLedger(ledger, first_key, tenant, original_id, original).prepare()
    stale = WitnessRegistry((original_entry, next_entry.model_copy(update={"status": "retired"})))
    with pytest.raises(ValueError, match="status would roll back"):
        WitnessLedger(ledger, first_key, tenant, original_id, stale).prepare()

    with _witness(tmp_path, tls_material, tenant=tenant, witness_id=next_id, key_file=next_file,
                  registry_path=path, database=restored) as (origin, _, reader):
        verifier = RemoteWitness(origin, tenant, next_id, rotated, token=reader, ca_file=certificate)
        assert anyio.run(verifier.head) == second_receipt
        with pytest.raises(WitnessError, match="Witness rollback"):
            anyio.run(lambda: verifier.head(trusted_floor=new_receipt))


def test_postgres_retention_uses_independent_rotated_receipts_and_rejects_revoked_boundaries(
    audit_history, monkeypatch, tls_material, tmp_path,
):
    (alpha, beta), settings, last, first_key, first_file, ledger = audit_history
    tenant = alpha["tenant_id"]
    path = tmp_path / "enterprise-witness-trust.json"
    first_entry = _registration(tenant, WITNESS_ID, first_key)
    first_registry = _registry(path, first_entry)
    monkeypatch.setenv("SYNDRA_ENTERPRISE_WITNESS_KEYS_FILE", str(path))
    certificate, _ = tls_material

    with (
        _witness(tmp_path, tls_material, tenant=tenant, witness_id=WITNESS_ID, key_file=first_file,
                 registry_path=path, database=ledger) as (origin, publisher, _),
        network_app(settings) as api,
        client(api, alpha["credential"]["token"]) as owner,
    ):
        success(owner.put("/v1/audit/retention", json={"retention_days": 30}))
        first = AnchorChallenge.model_validate(success(owner.get("/v1/audit/anchor-challenge", params={"sequence": 1})))
        writer = RemoteWitness(origin, tenant, WITNESS_ID, first_registry, token=publisher, ca_file=certificate)
        initial = anyio.run(writer.publish, first)
        success(owner.post("/v1/audit/anchors", json=initial.model_dump(mode="json")), 201)

    next_id = "retention-rotation"
    next_key = Ed25519PrivateKey.generate()
    next_file = tmp_path / "rotated-retention.pem"
    next_file.write_bytes(_pem(next_key))
    retired = first_entry.model_copy(update={"status": "retired"})
    next_entry = _registration(tenant, next_id, next_key, stream_id=WITNESS_ID)
    rotated = _registry(path, retired, next_entry)
    with (
        _witness(tmp_path, tls_material, tenant=tenant, witness_id=next_id, key_file=next_file,
                 registry_path=path, database=ledger) as (origin, publisher, reader),
        network_app(settings) as api,
        client(api, alpha["credential"]["token"]) as owner,
        client(api, beta["credential"]["token"]) as second,
    ):
        challenge = AnchorChallenge.model_validate(
            success(owner.get("/v1/audit/anchor-challenge", params={"sequence": last["sequence"]})),
        )
        writer = RemoteWitness(origin, tenant, next_id, rotated, token=publisher, ca_file=certificate)
        witness = RemoteWitness(origin, tenant, next_id, rotated, token=reader, ca_file=certificate)
        signed = anyio.run(writer.publish, challenge)
        assert signed.previous_sequence == initial.sequence and signed.previous_digest == initial.digest
        assert second.post("/v1/audit/anchors", json=signed.model_dump(mode="json")).status_code == 422
        success(owner.post("/v1/audit/anchors", json=initial.model_dump(mode="json")), 201)
        success(owner.post("/v1/audit/anchors", json=signed.model_dump(mode="json")), 201)
        external_head = anyio.run(lambda: witness.head(trusted_floor=initial))
        unsupported_local_head = AnchorChallenge.model_validate(
            success(owner.get("/v1/audit/anchor-challenge", params={"sequence": initial.sequence})),
        )
        with pytest.raises(WitnessError, match="behind the independent witness"):
            compare_local_checkpoint(unsupported_local_head, external_head)
        compare_local_checkpoint(challenge, external_head)

    _registry(path, retired.model_copy(update={"status": "revoked"}), next_entry)
    with network_app(settings) as api, client(api, alpha["credential"]["token"]) as owner:
        assert owner.post("/v1/audit/anchors", json=initial.model_dump(mode="json")).status_code == 422
        boundary = {"through_sequence": initial.sequence, "witness_id": initial.witness_id}
        refused = owner.post("/v1/audit/retention/sweep", json=boundary)
        assert refused.status_code == 409 and "failed verification" in refused.json()["detail"]
        result = success(owner.post("/v1/audit/retention/sweep", json={
            "through_sequence": signed.sequence, "witness_id": signed.witness_id,
        }))
        assert result["retired_through"] == signed.sequence
        envelope = success(owner.get("/v1/audit/export"))
        assert envelope["integrity_valid"]
        assert AnchorReceipt.model_validate(envelope["retention_anchor"]) == signed
