"""Verify restored and former deployment authority against a retained TCP target."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import replace
import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from uuid import uuid4

import pytest

from test_control_plane import add_agent, add_member, bootstrap, client, create_app, network_app, psycopg, success, tenants  # noqa: F401
from test_external_effects import _form, _policy, accounts, business_api  # noqa: F401

from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

from agentbus.enterprise.config import Settings
from agentbus.enterprise.db import migrate
from agentbus.enterprise.effects import INVOICE_OPERATION, claim_probe
from agentbus.enterprise.recovery_gate import (
    AUTHORITY_FILE, INCARNATION, _audit_heads, _database_identity, bind_reviewed_database,
)


@contextmanager
def _disposable_database(admin, service):
    name = f"syndra_restore_{uuid4().hex[:12]}"
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name)))
        try:
            yield make_conninfo(admin, dbname=name), make_conninfo(service, dbname=name)
        finally:
            conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def _postgres_tool(executable, dsn, *args):
    parsed = conninfo_to_dict(dsn)
    environment = dict(os.environ)
    if (password := parsed.pop("password", None)) is not None:
        environment["PGPASSWORD"] = password
    subprocess.run((executable, "--dbname", make_conninfo(**parsed), *map(str, args)),
                   env=environment, capture_output=True, check=True, timeout=45)


def _write(path, record):
    pending = path.with_suffix(".pending")
    pending.write_text(json.dumps(record), encoding="utf-8")
    pending.replace(path)


def _identity(dsn):
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        return _database_identity(conn)


def _heads(dsn):
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        return _audit_heads(conn)


def _activate(dsn, authority_path, review_path, authority, independently_retained_heads):
    _write(authority_path, authority)
    _write(review_path, {
        "version": 1, "incarnation": authority["incarnation"], "tenant_heads": independently_retained_heads,
        "cutover_review_sha256": hashlib.sha256(b"owned effect history and writer fencing review").hexdigest(),
    })
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as conn:
        record = bind_reviewed_database(conn, authority_path, review_path)
        heads_after_binding = _audit_heads(conn)
        assert bind_reviewed_database(conn, authority_path, review_path) == record
        assert _audit_heads(conn) == heads_after_binding
    assert record["tenants"] == len(independently_retained_heads)
    _write(authority_path, {**authority, "state": "active"})


def _report_target(business_api, operation_id):
    with sqlite3.connect(business_api["database"]) as independent:
        count, = independent.execute("SELECT count(*) FROM operations").fetchone()
        operation = independent.execute(
            "SELECT invoice,status,result,revision FROM operations WHERE operation_id = ?", (operation_id,)
        ).fetchone()
        history = independent.execute(
            "SELECT revision,status FROM history WHERE operation_id = ?", (operation_id,)
        ).fetchone()
    assert (count, operation, history) == (1, ("ordinary", "approved", "applied", 1), (1, "approved"))


def test_restored_snapshot_quarantines_revoked_identity_and_consumed_approval(business_api, tmp_path, monkeypatch):
    admin, service = os.getenv("SYNDRA_ENTERPRISE_TEST_ADMIN_DSN"), os.getenv("SYNDRA_ENTERPRISE_TEST_DSN")
    if not (admin and service):
        pytest.skip("Provide disposable PostgreSQL admin and restricted-role test DSNs")
    authority_path, review_path = tmp_path / "authority.json", tmp_path / "review.json"
    stale_dump, current_dump = tmp_path / "before.dump", tmp_path / "after.dump"
    tenant = "restore-" + uuid4().hex[:12]
    catalog = tmp_path / "connector.json"
    _write(catalog, [{"tenant": tenant, **business_api["entry"]}])

    with ExitStack() as stack:
        source, source_service = stack.enter_context(_disposable_database(admin, service))
        stale, stale_service = stack.enter_context(_disposable_database(admin, service))
        restored, restored_service = stack.enter_context(_disposable_database(admin, service))
        migrate(source)
        with psycopg.connect(source, row_factory=dict_row, autocommit=True) as conn:
            owner_token = bootstrap(conn, tenant, tenant, "owner", 3600)["credential"]["token"]
        settings = Settings(source_service, preview=True, effect_connectors=str(catalog))
        unenrolled_url = stack.enter_context(network_app(create_app(settings)))
        unenrolled = stack.enter_context(client(unenrolled_url, owner_token))
        assert success(unenrolled.get("/v1/me"))["role"] == "owner"
        initial = {"version": 1, "incarnation": uuid4().hex, "state": "quarantined", **_identity(source)}
        _activate(source, authority_path, review_path, initial, _heads(source))
        # A running runtime from before enrollment sees the binding on its next transaction.
        assert unenrolled.get("/v1/me").status_code == 503
        with psycopg.connect(source_service, autocommit=True) as restricted:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                restricted.execute("SELECT * FROM syndra_enterprise.recovery_incarnation")
        monkeypatch.setenv(AUTHORITY_FILE, str(authority_path))
        monkeypatch.setenv(INCARNATION, initial["incarnation"])
        original_url = stack.enter_context(network_app(create_app(settings)))
        owner = stack.enter_context(client(original_url, owner_token))
        assert success(owner.get("/readyz"))["status"] == "ready"
        _write(authority_path, {**initial, "state": "invalid"})
        assert owner.get("/readyz").status_code == 503
        assert owner.get("/v1/me").status_code == 503
        _write(authority_path, {**initial, "state": "active"})
        approver = stack.enter_context(client(original_url, add_member(owner, "reviewer", "approver")))
        security = stack.enter_context(client(original_url, add_member(owner, "security", "security_admin")))
        agent, credential = add_agent(owner, INVOICE_OPERATION)
        token = credential["token"]
        workload = stack.enter_context(client(original_url, token))
        success(owner.post("/v1/policies", json=_policy()), 201)
        action = success(workload.post("/v1/actions/submit", json=_form(agent, "ordinary", "restore-once")))
        endpoint = f"/v1/actions/{action['id']}"
        success(approver.post(endpoint + "/approvals", json={"decision": "approve"}))
        assert success(security.post(endpoint + "/approvals", json={"decision": "approve"}))["state"] == "READY"
        _postgres_tool("pg_dump", source, "--format=custom", "--file", stale_dump)

        assert success(workload.post(endpoint + "/execute"))["verification_state"] == "VERIFIED_SUCCESS"
        receipt = success(owner.get(endpoint + "/receipt"))
        operation_id = receipt["receipt"]["observation"]["operation_id"]
        _report_target(business_api, operation_id)
        success(owner.delete(f"/v1/agents/{agent}/credentials/{credential['id']}"), 204)
        assert workload.get("/v1/me").status_code == 401
        _postgres_tool("pg_dump", source, "--format=custom", "--file", current_dump)
        retained_heads = _heads(source)

        # The stored original binding cannot be reused at a different database OID.
        _postgres_tool("pg_restore", stale, "--exit-on-error", stale_dump)
        assert _identity(stale) != _identity(source)
        stale_url = stack.enter_context(network_app(create_app(replace(settings, dsn=stale_service))))
        copied_token = stack.enter_context(client(stale_url, token))
        assert copied_token.get("/healthz").status_code == 200
        assert copied_token.get("/readyz").status_code == 503
        assert copied_token.get("/v1/me").status_code == 503
        assert copied_token.post(endpoint + "/execute").status_code == 503

        # The former process remains reachable while its independent authority is withdrawn.
        quarantine = {"version": 1, "incarnation": uuid4().hex, "state": "quarantined", **_identity(stale)}
        _write(authority_path, quarantine)
        business_api["rotate_writer"]()
        assert owner.get("/healthz").status_code == 200
        assert owner.get("/v1/me").status_code == 503
        with psycopg.connect(stale) as offline:
            assert offline.execute(
                "SELECT state FROM syndra_enterprise.actions WHERE id = %s", (action["id"],)
            ).fetchone() == ("READY",)
            assert offline.execute(
                "SELECT revoked_at FROM syndra_enterprise.credentials WHERE id = %s", (credential["id"],)
            ).fetchone() == (None,)
        with pytest.raises(ValueError, match="independently retained inventory"):
            _activate(stale, authority_path, review_path, quarantine, retained_heads)
        assert copied_token.post(endpoint + "/execute").status_code == 503

        # Omission of the local manifest cannot silently opt out an enrolled restore.
        monkeypatch.delenv(AUTHORITY_FILE)
        monkeypatch.delenv(INCARNATION)
        omitted_url = stack.enter_context(network_app(create_app(replace(settings, dsn=stale_service))))
        omitted = stack.enter_context(client(omitted_url, token))
        assert omitted.get("/readyz").status_code == 503
        assert omitted.post(endpoint + "/execute").status_code == 503

        # Bind a separate copy containing the exact independently retained post-revocation history.
        _postgres_tool("pg_restore", restored, "--exit-on-error", current_dump)
        fresh = {"version": 1, "incarnation": uuid4().hex, "state": "quarantined", **_identity(restored)}
        _activate(restored, authority_path, review_path, fresh, retained_heads)
        monkeypatch.setenv(AUTHORITY_FILE, str(authority_path))
        monkeypatch.setenv(INCARNATION, fresh["incarnation"])
        destination = stack.enter_context(network_app(create_app(replace(settings, dsn=restored_service))))
        restored_owner = stack.enter_context(client(destination, owner_token))
        revoked = stack.enter_context(client(destination, token))
        assert success(restored_owner.get("/readyz"))["status"] == "ready"
        assert revoked.get("/v1/me").status_code == 401
        assert revoked.post(endpoint + "/execute").status_code == 401
        assert success(restored_owner.get(endpoint + "/receipt")) == receipt
        assert owner.get("/v1/me").status_code == 503
        assert business_api["calls"]["ordinary"] == 1
        _report_target(business_api, operation_id)

@contextmanager
def _paused_owned_child(process):
    if os.name != "nt":
        os.kill(process.pid, signal.SIGSTOP)
        try:
            yield
        finally:
            os.kill(process.pid, signal.SIGCONT)
        return

    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    native = ctypes.WinDLL("ntdll")
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    native.NtSuspendProcess.argtypes = native.NtResumeProcess.argtypes = (wintypes.HANDLE,)
    native.NtSuspendProcess.restype = native.NtResumeProcess.restype = wintypes.LONG
    handle = kernel.OpenProcess(0x0800, False, process.pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if native.NtSuspendProcess(handle) != 0:
            raise RuntimeError("Could not suspend the owned qualification process")
        try:
            yield
        finally:
            if native.NtResumeProcess(handle) != 0:
                raise RuntimeError("Could not resume the owned qualification process")
    finally:
        kernel.CloseHandle(handle)


def test_paused_former_sender_loses_target_authority_and_observation_fence(accounts, business_api, tmp_path):
    action = accounts.create("recovery", "delayed-former-sender")
    accounts.approve(action["id"])
    marker = tmp_path / "child-ready"
    program = """
import os
from pathlib import Path
import sys
from agentbus.enterprise.actions import ActionService
from agentbus.enterprise.auth import Authentication
from agentbus.enterprise.db import Database
from agentbus.enterprise.effects import BusinessHttpConnector, load_effect_connectors

class PauseBeforeTransport(BusinessHttpConnector):
    def dispatch(self, probe):
        ready = Path(os.environ["SYNDRA_TEST_READY_PATH"])
        pending = ready.with_suffix(".pending")
        pending.write_text(probe.operation_id, encoding="ascii")
        pending.replace(ready)
        assert sys.stdin.buffer.read(1) == b"R"
        super().dispatch(probe)

db = Database(os.environ["SYNDRA_TEST_EFFECT_DSN"])
db.open()
try:
    db.check()
    connector, = load_effect_connectors(os.environ["SYNDRA_TEST_EFFECT_CATALOG"], preview=True).values()
    principal = Authentication(db, preview=True).identify(os.environ["SYNDRA_TEST_EFFECT_TOKEN"])
    actions = ActionService(db, effect_connectors={
        (connector.tenant, connector.name): PauseBeforeTransport(**connector.model_dump()),
    })
    result = actions.execute(principal, os.environ["SYNDRA_TEST_EFFECT_ACTION"])
    assert result["state"] == "DISPATCHED"
finally:
    db.close()
"""
    env = {
        **os.environ, "SYNDRA_TEST_EFFECT_DSN": accounts.settings.dsn,
        "SYNDRA_TEST_EFFECT_CATALOG": str(accounts.catalog),
        "SYNDRA_TEST_EFFECT_TOKEN": accounts.credential["token"], "SYNDRA_TEST_EFFECT_ACTION": action["id"],
        "SYNDRA_TEST_READY_PATH": str(marker),
    }
    tenant, action_id = accounts.tenant, action["id"]
    process = subprocess.Popen((sys.executable, "-c", program), env=env, stdin=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 10
        while not marker.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.exists() and process.poll() is None
        operation_id = marker.read_text(encoding="ascii")
        with _paused_owned_child(process):
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                with accounts.app.state.db.transaction(tenant) as conn:
                    record = conn.execute(
                        """
                        SELECT verification_dispatched_at, verification_lease_until <= clock_timestamp() AS expired
                        FROM action_reconciliation_outbox WHERE action_id = %s
                        """, (action_id,),
                    ).fetchone()
                    assert record["verification_dispatched_at"] is not None
                    if record["expired"]:
                        successor = claim_probe(conn, tenant, action_id)
                        break
                time.sleep(0.1)
            else:
                pytest.fail("The original observation lease did not expire")
            assert successor and successor.operation_id == operation_id and successor.verification_fence == 2
            success(accounts.owner.delete(
                f"/v1/agents/{accounts.agent}/credentials/{accounts.credential['id']}"
            ), 204)
            assert accounts.workload.get("/v1/me").status_code == 401
            business_api["rotate_writer"]()
            process.stdin.write(b"R")
            process.stdin.flush()
        assert process.wait(timeout=10) == 0
    finally:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=10)
        process.stdin.close()

    assert business_api["rejected_writes"]["writer"] == 1
    assert business_api["calls"]["recovery"] == 0
    with sqlite3.connect(business_api["database"]) as target:
        assert target.execute("SELECT count(*) FROM operations").fetchone() == (0,)
        assert target.execute("SELECT status,revision FROM invoices WHERE invoice='recovery'").fetchone() == ("draft", 0)
    with accounts.app.state.db.transaction(tenant) as conn:
        owned = conn.execute(
            """
            SELECT verification_fence, verification_lease_until IS NOT NULL AS leased, processed_at
            FROM action_reconciliation_outbox WHERE action_id = %s
            """, (action_id,),
        ).fetchone()
        assert owned == {"verification_fence": 2, "leased": True, "processed_at": None}
    # Missing history is an unresolved observation. Retain the same operation for later reconciliation.
    state = accounts.service._observe_prepared_effect(successor)
    assert state["state"] == "DISPATCHED"
    with accounts.app.state.db.transaction(tenant) as conn:
        retained = conn.execute(
            """
            SELECT i.operation_id, o.processed_at
            FROM verified_effect_intents i JOIN action_reconciliation_outbox o
                ON (o.tenant_id, o.action_id) = (i.tenant_id, i.action_id)
            WHERE i.action_id = %s
            """, (action_id,),
        ).fetchone()
        assert retained == {"operation_id": operation_id, "processed_at": None}
    assert business_api["rejected_writes"]["writer"] == 1
