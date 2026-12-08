"""Exercise retirement, external witnessing and legal holds through the real PostgreSQL service."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("psycopg_pool")
pytest.importorskip("cryptography")
pytest.importorskip("jwt")
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from psycopg.rows import dict_row

from agentbus.enterprise import audit
from agentbus.enterprise.__main__ import bootstrap
from agentbus.enterprise.audit_witness import AnchorChallenge, AnchorReceipt, attest, verify_receipt
from agentbus.enterprise.config import Settings
from agentbus.enterprise.db import migrate, scoped_transaction

from test_control_plane import add_member, client, network_app, success, tenants

WITNESS_ID = "independent-audit"


def stamp(
    request: dict,
    key_path: Path,
    ledger: Path,
    *,
    check: bool = True,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable, "-m", "agentbus.enterprise.audit_witness",
            "--ledger", str(ledger), "--private-key", str(key_path),
            "--tenant", request["tenant_id"], "--witness-id", WITNESS_ID,
        ],
        input=json.dumps(request).encode("utf-8"),
        capture_output=True,
        timeout=15,
        check=check,
    )


def new_witness_files(tmp_path: Path):
    key = Ed25519PrivateKey.generate()
    key_path = tmp_path / "isolated-witness.pem"
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    return key, key_path, tmp_path / "independent-witness.sqlite3"


def test_external_process_witness_retains_append_history_and_rejects_a_conflict(tmp_path):
    key, key_path, ledger = new_witness_files(tmp_path)
    first = AnchorChallenge(tenant_id="first", sequence=1, digest="1" * 64).model_dump()
    second = {**first, "sequence": 2, "digest": "2" * 64}
    first_wire = stamp(first, key_path, ledger).stdout
    next_receipt = AnchorReceipt.model_validate_json(stamp(second, key_path, ledger).stdout)
    assert (next_receipt.previous_sequence, next_receipt.previous_digest) == (1, "1" * 64)
    assert verify_receipt(next_receipt, {"first": {WITNESS_ID: key.public_key()}})
    assert stamp(first, key_path, ledger).stdout == first_wire
    rejected = stamp({**second, "digest": "3" * 64}, key_path, ledger, check=False)
    assert rejected.returncode == 1
    assert b"different digest" in rejected.stderr
    forged = next_receipt.model_copy(update={"digest": "3" * 64})
    assert not verify_receipt(forged, {"first": {WITNESS_ID: key.public_key()}})


@pytest.fixture
def audit_history(tmp_path, monkeypatch):
    admin = os.getenv("SYNDRA_ENTERPRISE_TEST_ADMIN_DSN")
    service = os.getenv("SYNDRA_ENTERPRISE_TEST_DSN")
    if not (admin and service):
        pytest.skip("Provide disposable PostgreSQL admin and restricted-role test DSNs")
    migrate(admin)
    assert migrate(admin) == []
    names = [f"retention-{uuid4().hex[:12]}" for _ in range(2)]
    old_time = datetime.now(timezone.utc) - timedelta(days=90)

    class ExpiredEventClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return old_time.astimezone(tz) if tz else old_time.replace(tzinfo=None)

    with monkeypatch.context() as patch:
        patch.setattr(audit, "datetime", ExpiredEventClock)
        with psycopg.connect(admin, row_factory=dict_row, autocommit=True) as connection:
            tenants = [bootstrap(connection, tenant, tenant, "owner", 3600) for tenant in names]
            with scoped_transaction(connection, names[0]):
                last = audit.append_event(connection, names[0], "owner", "history.imported", "old-action", {"sample": True})
    key, key_path, ledger = new_witness_files(tmp_path)
    public = base64.b64encode(key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode("ascii")
    public_keys = tmp_path / "trusted-witnesses.json"
    public_keys.write_text(json.dumps([{"tenant_id": names[0], "witness_id": WITNESS_ID, "public_key": public}]), encoding="utf-8")
    monkeypatch.setenv("SYNDRA_ENTERPRISE_WITNESS_KEYS_FILE", str(public_keys))
    yield tenants, Settings(service, preview=True), last, key, key_path, ledger


def test_retirement_honors_legal_holds_and_preserves_verifiable_audit_exports(audit_history):
    (alpha, beta), settings, last, key, private_key, ledger = audit_history
    tenant = alpha["tenant_id"]
    trusted = {tenant: {WITNESS_ID: key.public_key()}}
    with network_app(settings) as url:
        with client(url, alpha["credential"]["token"]) as owner, client(url, beta["credential"]["token"]) as other:
            assert success(owner.get("/v1/audit/retention"))["retention_days"] is None
            success(owner.put("/v1/audit/retention", json={"retention_days": 30}))
            assert success(owner.get("/v1/audit/retention"))["candidate_sequence"] == last["sequence"]
            hold = success(owner.post("/v1/audit/holds", json={
                "from_sequence": 2, "through_sequence": last["sequence"], "case_reference": "case-024",
            }), 201)
            assert success(other.get("/v1/audit/holds")) == {"items": []}
            assert other.post(f"/v1/audit/holds/{hold['id']}/release").status_code == 404
            assert success(owner.get("/v1/audit/retention"))["candidate_sequence"] == 1

            first = success(owner.get("/v1/audit/anchor-challenge"))
            first_receipt = json.loads(stamp(first, private_key, ledger).stdout)
            assert other.post("/v1/audit/anchors", json=first_receipt).status_code == 422
            put = success(owner.post("/v1/audit/anchors", json=first_receipt), 201)
            again = success(owner.post("/v1/audit/anchors", json=first_receipt), 201)
            assert put == again
            last_challenge = success(owner.get("/v1/audit/anchor-challenge", params={"sequence": last["sequence"]}))
            last_receipt = json.loads(stamp(last_challenge, private_key, ledger).stdout)
            forged = {**last_receipt, "digest": "0" * 64}
            assert owner.post("/v1/audit/anchors", json=forged).status_code == 422
            success(owner.post("/v1/audit/anchors", json=last_receipt), 201)
            assert success(other.get("/v1/audit/anchors")) == {"items": []}

            through_held = {"through_sequence": last["sequence"], "witness_id": WITNESS_ID}
            assert owner.post("/v1/audit/retention/sweep", json=through_held).status_code == 409
            with psycopg.connect(settings.dsn, autocommit=True) as connection:
                with pytest.raises(psycopg.errors.CheckViolation), scoped_transaction(connection, tenant):
                    connection.execute(
                        "SELECT retire_audit_prefix(%s,%s,%s,%s)",
                        (last["sequence"], last["digest"], WITNESS_ID, "owner"),
                    )
                with pytest.raises(psycopg.errors.InsufficientPrivilege), scoped_transaction(connection, tenant):
                    connection.execute("DELETE FROM audit_events WHERE sequence = 1")
                with pytest.raises(psycopg.errors.InsufficientPrivilege), scoped_transaction(connection, tenant):
                    connection.execute("UPDATE audit_anchors SET digest = 'forbidden'")
                with pytest.raises(psycopg.errors.InsufficientPrivilege), scoped_transaction(connection, tenant):
                    connection.execute("UPDATE audit_retention_state SET retired_through = 1")

            first_retirement = success(owner.post("/v1/audit/retention/sweep", json={
                "through_sequence": 1, "witness_id": WITNESS_ID,
            }))
            assert first_retirement["deleted"] == 1
            assert first_retirement["retired_digest"] == first_receipt["digest"]
            exported = success(owner.get("/v1/audit/export"))
            assert exported["integrity_valid"] and exported["events"][0]["sequence"] == 2
            assert exported["retention_anchor"] == first_receipt
            assert verify_receipt(AnchorReceipt.model_validate(exported["retention_anchor"]), trusted)
            assert exported["requested_after"] == 0 and exported["after"] == 1

            release = success(owner.post(f"/v1/audit/holds/{hold['id']}/release"))
            assert release["released_by"] == "owner"
            assert success(owner.post(f"/v1/audit/holds/{hold['id']}/release")) == release
            retired = success(owner.post("/v1/audit/retention/sweep", json=through_held))
            assert retired["deleted"] == last["sequence"] - 1
            assert success(owner.post("/v1/audit/retention/sweep", json=through_held))["deleted"] == 0
            assert success(owner.post("/v1/audit/retention/sweep", json={
                "through_sequence": 1, "witness_id": WITNESS_ID,
            }))["deleted"] == 0
            assert owner.get("/v1/audit/export", params={"after": 1}).status_code == 410
            package = success(owner.get("/v1/compliance/evidence"))
            cursor = package["package"]["audit_cursor"]
            assert cursor["integrity_valid"] and cursor["retired_through"] == last["sequence"]
            assert cursor["retention_anchor"] == last_receipt
            assert success(other.get("/v1/audit/export"))["retired_through"] == 0


def test_retention_and_hold_race_has_a_single_winner(audit_history):
    (alpha, _beta), settings, last, key, _key_path, ledger = audit_history
    with network_app(settings) as url:
        with client(url, alpha["credential"]["token"]) as owner:
            auditor_token = add_member(owner, "evidence-reviewer", "auditor")
            with client(url, auditor_token) as auditor:
                assert auditor.put("/v1/audit/retention", json={"retention_days": 30}).status_code == 403
                assert auditor.post("/v1/audit/holds", json={"from_sequence": 1, "case_reference": "audit"}).status_code == 403
                assert success(auditor.get("/v1/audit/holds")) == {"items": []}
            success(owner.put("/v1/audit/retention", json={"retention_days": 30}))
            sweep_body = {"through_sequence": last["sequence"], "witness_id": WITNESS_ID}
            assert owner.post("/v1/audit/retention/sweep", json=sweep_body).status_code == 409
            challenge = success(owner.get("/v1/audit/anchor-challenge"))
            receipt = attest(ledger, key, WITNESS_ID, AnchorChallenge.model_validate(challenge))
            success(owner.post("/v1/audit/anchors", json=receipt.model_dump(mode="json")), 201)

        barrier = Barrier(2)

        def post(path, payload):
            with client(url, alpha["credential"]["token"]) as owner:
                barrier.wait(timeout=10)
                return owner.post(path, json=payload).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            hold = pool.submit(post, "/v1/audit/holds", {"from_sequence": 1, "case_reference": "racing-case"})
            sweep = pool.submit(post, "/v1/audit/retention/sweep", sweep_body)
            assert (hold.result(), sweep.result()) in {(201, 409), (410, 200)}


def test_siem_pagination_is_tenant_scoped_and_excludes_raw_event_details(tenants):
    (alpha, beta), settings = tenants
    with network_app(settings) as url:
        with client(url, alpha["credential"]["token"]) as owner, client(url, beta["credential"]["token"]) as other:
            auditor_token = add_member(owner, "siem-auditor", "auditor")
            operator_token = add_member(owner, "non-auditor", "operator")
            route = "/v1/security/siem-export"
            marker = "fixture-private-raw-event-details"
            with psycopg.connect(settings.dsn, row_factory=dict_row) as service, scoped_transaction(service, alpha["tenant_id"]) as conn:
                audit.append_event(conn, alpha["tenant_id"], "owner", "security.alert.opened", "alert-ref", {"secret": marker})

            with client(url, operator_token) as operator, client(url, auditor_token) as auditor:
                assert operator.post(route, json={}).status_code == 403
                cursor = 0
                received = []
                for _ in range(20):
                    response = auditor.post(route, json={"after": cursor, "limit": 2})
                    page = success(response)
                    assert response.headers["cache-control"] == "no-store"
                    assert marker not in response.text and '"details"' not in response.text
                    assert len(page["events"]) <= 2
                    if not page["events"]:
                        assert page["next_after"] == page["head_sequence"] == cursor
                        break
                    received.extend(page["events"])
                    cursor = page["next_after"]
                else:
                    pytest.fail("SIEM export activity prevented the cursor from converging")

                assert [row["event"]["sequence"] for row in received] == list(range(1, cursor + 1))
                assert {row["organization"]["id"] for row in received} == {alpha["tenant_id"]}
                assert len({row["event"]["id"] for row in received}) == len(received)
                alert, = [row for row in received if row["event"]["action"] == "security.alert.opened"]
                assert alert["event"]["kind"] == "alert" and alert["syndra"]["target_id"] == "alert-ref"
                assert len(alert["event"]["hash"]) == 64
                assert auditor.post(route, json={"after": cursor + 1}).status_code == 422
                assert auditor.post(route, json={"limit": 251}).status_code == 422

            other_events = success(other.post(route, json={}))["events"]
            assert other_events
            assert {row["organization"]["id"] for row in other_events} == {beta["tenant_id"]}
            assert not any(row["event"]["action"] == "security.alert.opened" for row in other_events)
