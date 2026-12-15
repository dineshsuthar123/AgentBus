"""Governed HTTP effects against a separate TCP business service and restricted PostgreSQL."""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from contextlib import ExitStack
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from secrets import token_urlsafe
import socket
import sqlite3
import subprocess
import sys
import threading
import time

import pytest
from fastapi import HTTPException

from test_control_plane import (
    action, add_agent, add_member, client, create_app, network_app, psycopg, success, tenants,
)
from test_runtime import worker_process

from agentbus.enterprise.actions import ActionService
from agentbus.enterprise.audit import digest_json
from agentbus.enterprise.effects import INVOICE_OPERATION, claim_probe, load_effect_connectors
from agentbus.enterprise.runtime.models import digest


@pytest.fixture
def business_api(tmp_path, monkeypatch):
    database = tmp_path / "invoices.db"
    calls = Counter()
    writer_env, observer_env = "SYNDRA_TEST_INVOICE_WRITER", "SYNDRA_TEST_INVOICE_OBSERVER"
    writer, observer = token_urlsafe(24), token_urlsafe(24)
    authorized_writer = [writer]
    rejected_writes = Counter()
    monkeypatch.setenv(writer_env, writer)
    monkeypatch.setenv(observer_env, observer)
    with sqlite3.connect(database) as db:
        db.executescript("""
            CREATE TABLE invoices (
                invoice TEXT PRIMARY KEY, revision INTEGER NOT NULL, status TEXT NOT NULL
            );
            CREATE TABLE operations (
                operation_id TEXT PRIMARY KEY, invoice TEXT NOT NULL, expected_revision INTEGER NOT NULL,
                status TEXT NOT NULL, result TEXT NOT NULL, revision INTEGER NOT NULL
            );
            CREATE TABLE history (
                invoice TEXT NOT NULL, revision INTEGER NOT NULL, operation_id TEXT NOT NULL, status TEXT NOT NULL,
                PRIMARY KEY (invoice, revision)
            );
        """)
        db.executemany(
            "INSERT INTO invoices VALUES (?, 0, 'draft')",
            [(name,) for name in ("ordinary", "lost", "partial", "ack-only", "recovery")],
        )

    class Business(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, status, body=None):
            data = json.dumps(body if body is not None else {}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_PATCH(self):
            if self.headers.get("Authorization") != f"Bearer {authorized_writer[0]}":
                rejected_writes["writer"] += 1
                self.reply(401)
                return
            _, version, collection, invoice, field = self.path.split("/")
            assert (version, collection, field) == ("v1", "invoices", "status")
            calls[invoice] += 1
            operation_id = self.headers["Idempotency-Key"]
            expected = int(self.headers["If-Match"].strip('"'))
            requested = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["status"]
            if invoice == "ack-only":
                self.reply(200, {"reported": "applied"})
                return
            with sqlite3.connect(database) as db:
                db.execute("BEGIN IMMEDIATE")
                prior = db.execute("SELECT 1 FROM operations WHERE operation_id = ?", (operation_id,)).fetchone()
                current, = db.execute("SELECT revision FROM invoices WHERE invoice = ?", (invoice,)).fetchone()
                if prior is None:
                    result = "conflict"
                    if current == expected:
                        result = "applied"
                        current += 1
                        observed = "voided" if invoice == "partial" else requested
                        db.execute("UPDATE invoices SET revision = ?, status = ? WHERE invoice = ?",
                                   (current, observed, invoice))
                        db.execute("INSERT INTO history VALUES (?, ?, ?, ?)", (invoice, current, operation_id, observed))
                    db.execute("INSERT INTO operations VALUES (?, ?, ?, ?, ?, ?)",
                               (operation_id, invoice, expected, requested, result, current))
            if invoice == "lost":
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            self.reply(200, {"reported": "received"})

        def do_GET(self):
            if self.headers.get("Authorization") != f"Bearer {observer}":
                self.reply(401)
                return
            route = self.path.strip("/").split("/")
            with sqlite3.connect(database) as db:
                db.row_factory = sqlite3.Row
                if route[:2] == ["v1", "operations"] and len(route) == 3:
                    row = db.execute("SELECT * FROM operations WHERE operation_id = ?", (route[2],)).fetchone()
                elif route[:2] == ["v1", "invoices"] and len(route) == 5 and route[3] == "revisions":
                    row = db.execute("SELECT * FROM history WHERE invoice = ? AND revision = ?",
                                     (route[2], route[4])).fetchone()
                else:
                    row = None
            self.reply(200 if row else 404, dict(row) if row else None)

    def rotate_writer():
        value = token_urlsafe(24)
        authorized_writer[0] = value
        monkeypatch.setenv(writer_env, value)

    with ThreadingHTTPServer(("127.0.0.1", 0), Business) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield {
                "calls": calls, "database": database, "rotate_writer": rotate_writer,
                "rejected_writes": rejected_writes, "entry": {
                    "name": "owned-billing", "revision": "1", "origin": f"http://127.0.0.1:{server.server_port}",
                    "writer_credential_env": writer_env, "observer_credential_env": observer_env,
                },
                "secret_values": (writer, observer),
            }
        finally:
            server.shutdown()
            thread.join(timeout=5)


def _policy(effect="REQUIRE_APPROVAL"):
    stages = [{"role": "approver"}, {"role": "security_admin"}] if effect == "REQUIRE_APPROVAL" else []
    return {"rules": [{"name": "Govern invoice transitions", "effect": effect,
                       "operation": INVOICE_OPERATION, "approval_stages": stages}]}


def _form(agent, name, key, *, expected=0):
    return action(agent, INVOICE_OPERATION, key, resource=f"invoice:owned-billing:{name}",
                  arguments={"expected_revision": expected, "status": "approved"})


class Accounts:
    def __init__(self, *, app, settings, tenant, catalog, owner, outsider, reviewer, security, workload, agent, credential):
        self.app, self.settings, self.tenant, self.catalog = app, settings, tenant, catalog
        self.owner, self.outsider, self.reviewer, self.security = owner, outsider, reviewer, security
        self.workload, self.agent, self.credential = workload, agent, credential

    @property
    def principal(self):
        return self.app.state.auth.identify(self.credential["token"])

    @property
    def service(self):
        return self.app.state.actions

    def create(self, invoice, key, expected=0):
        return success(self.workload.post("/v1/actions/submit", json=_form(self.agent, invoice, key, expected=expected)))

    def approve(self, action_id):
        url = f"/v1/actions/{action_id}/approvals"
        assert success(self.reviewer.post(url, json={"decision": "approve"}))["state"] == "PENDING_APPROVAL"
        assert success(self.security.post(url, json={"decision": "approve"}))["state"] == "READY"


@pytest.fixture
def accounts(tenants, business_api, tmp_path):
    (alpha, beta), settings = tenants
    tenant = alpha["tenant_id"]
    catalog = tmp_path / "effects.json"
    catalog.write_text(json.dumps([{"tenant": tenant, **business_api["entry"]}]), encoding="utf-8")
    application = create_app(replace(settings, effect_connectors=str(catalog)))
    with ExitStack() as stack:
        url = stack.enter_context(network_app(application))
        owner = stack.enter_context(client(url, alpha["credential"]["token"]))
        outsider = stack.enter_context(client(url, beta["credential"]["token"]))
        reviewer = stack.enter_context(client(url, add_member(owner, "invoice-approver", "approver")))
        security = stack.enter_context(client(url, add_member(owner, "invoice-security", "security_admin")))
        agent, credential = add_agent(owner, INVOICE_OPERATION)
        workload = stack.enter_context(client(url, credential["token"]))
        success(owner.post("/v1/policies", json=_policy()), 201)
        yield Accounts(app=application, settings=settings, tenant=tenant, catalog=catalog, owner=owner, outsider=outsider,
                       reviewer=reviewer, security=security, workload=workload, agent=agent, credential=credential)


def _expire(accounts, action_id, *, deadline=False):
    with psycopg.connect(os.environ["SYNDRA_ENTERPRISE_TEST_ADMIN_DSN"]) as connection:
        connection.execute(
            """
            UPDATE syndra_enterprise.action_reconciliation_outbox SET
                verification_lease_until = clock_timestamp() - interval '1 second',
                available_at = clock_timestamp() - interval '1 second'
            WHERE tenant_id = %s AND action_id = %s
            """,
            (accounts.tenant, action_id),
        )
        if deadline:
            connection.execute(
                """
                UPDATE syndra_enterprise.verified_effect_intents SET deadline_at = clock_timestamp() - interval '1 second'
                WHERE tenant_id = %s AND action_id = %s
                """,
                (accounts.tenant, action_id),
            )


def _prepare(accounts, action_id):
    principal = accounts.principal
    with accounts.app.state.db.transaction(accounts.tenant) as connection:
        return accounts.service.prepare_verified_effect(connection, principal, action_id)


def test_http_write_has_exact_approvals_pinned_contract_and_independent_receipt(accounts, business_api):
    workflow = accounts.workload
    success(accounts.owner.post("/v1/policies", json=_policy("ALLOW")), 201)
    assert accounts.create("ordinary", "allow-without-approval")["state"] == "DEFERRED"
    success(accounts.owner.post("/v1/policies", json=_policy()), 201)
    invalid = _form(accounts.agent, "ordinary", "invalid")
    invalid["arguments"]["expected_revision"] = True
    assert workflow.post("/v1/actions/submit", json=invalid).status_code == 422
    assert workflow.post("/v1/actions/submit", json={**invalid, "resource": "invoice:unconfigured:ordinary"}).status_code == 404

    result = accounts.create("ordinary", "once")
    path = f"/v1/actions/{result['id']}"
    assert result["state"] == "PENDING_APPROVAL"
    assert workflow.post(path + "/execute").status_code == 409
    assert accounts.outsider.get(path).status_code == 404
    assert accounts.security.post(path + "/approvals", json={"decision": "approve"}).status_code == 403
    accounts.approve(result["id"])
    assert workflow.post(path + "/dispatch").status_code == 403
    assert workflow.post(path + "/complete", json={"reported": {"applied": True}}).status_code == 403
    assert workflow.post("/v1/actions/submit", json=_form(accounts.agent, "ordinary", "once", expected=1)).status_code == 409

    catalog = accounts.service.effect_connectors
    connector, = catalog.values()
    accounts.service.effect_connectors = {(accounts.tenant, connector.name): connector.model_copy(update={"revision": "2"})}
    assert workflow.post(path + "/execute").status_code == 409
    assert business_api["calls"]["ordinary"] == 0
    accounts.service.effect_connectors = catalog

    assert success(workflow.post(path + "/execute"))["verification_state"] == "VERIFIED_SUCCESS"
    detail = success(accounts.owner.get(path))
    assert workflow.post(path + "/execute").status_code == 409
    receipt = success(accounts.owner.get(path + "/receipt"))
    assert receipt["sha256"] == digest_json(receipt["receipt"])
    evidence = receipt["receipt"]["observation"]
    assert evidence["version"] == 2 and evidence["connector_version"] == "1" and evidence["revision"] == 1
    assert detail["effect"]["operation_id"] == evidence["operation_id"]
    completion, = (event for event in success(accounts.owner.get("/v1/audit"))["items"]
                   if event["kind"] == "action.completed" and event["target_id"] == result["id"])
    assert completion["details"]["observation_digest"] == digest_json(evidence)
    assert evidence["postcondition_matches"] is True and evidence["operation_digest"] != evidence["revision_digest"]
    assert all(token not in json.dumps(receipt) for token in business_api["secret_values"])
    assert business_api["calls"]["ordinary"] == 1

    conflicting = accounts.create("ordinary", "conflict")
    accounts.approve(conflicting["id"])
    assert success(workflow.post(f"/v1/actions/{conflicting['id']}/execute"))["verification_state"] == "CONFLICT"
    with sqlite3.connect(business_api["database"]) as connection:
        assert connection.execute("SELECT revision,status FROM invoices WHERE invoice='ordinary'").fetchone() == (1, "approved")


def test_response_loss_and_partial_effect_use_independent_observation(accounts, business_api):
    for invoice, expected in (("lost", "VERIFIED_SUCCESS"), ("partial", "PARTIAL_SUCCESS")):
        action = accounts.create(invoice, invoice)
        accounts.approve(action["id"])
        result = success(accounts.workload.post(f"/v1/actions/{action['id']}/execute"))
        assert result["verification_state"] == expected
        assert result["observation"]["operator_review_required"] == (invoice == "partial")
        assert business_api["calls"][invoice] == 1


def test_acceptance_without_authoritative_evidence_stays_uncertain(accounts, business_api):
    action = accounts.create("ack-only", "no-proof")
    accounts.approve(action["id"])
    result = success(accounts.workload.post(f"/v1/actions/{action['id']}/execute"))
    assert result["state"] == "DISPATCHED" and result["verification_state"] is None
    _expire(accounts, action["id"], deadline=True)
    assert accounts.service.reconcile_due(accounts.tenant)
    current = success(accounts.owner.get(f"/v1/actions/{action['id']}"))
    assert current["verification_state"] == "UNCERTAIN"
    assert current["observation"]["reason"] == "verification_deadline_exceeded"
    assert current["observation"]["operator_review_required"] is True
    assert business_api["calls"]["ack-only"] == 1


def test_unused_permit_can_be_cancelled_or_expires_without_a_write(accounts, business_api):
    for key in ("operator-cancelled", "lease-expired", "live-policy-changed"):
        action = accounts.create("ordinary", key)
        accounts.approve(action["id"])
        principal = accounts.principal
        probe = _prepare(accounts, action["id"])
        url = f"/v1/actions/{action['id']}"
        if key == "operator-cancelled":
            assert success(accounts.owner.post(url + "/cancel"))["verification_state"] == "CANCELLED_BEFORE_EFFECT"
        else:
            if key == "live-policy-changed":
                success(accounts.owner.post("/v1/policies", json=_policy()), 201)
                with pytest.raises(HTTPException, match="Agent or policy changed"):
                    accounts.service.execute_prepared_effect(probe, principal)
            _expire(accounts, action["id"])
            assert accounts.service.reconcile_due(accounts.tenant)
        assert accounts.service.execute_prepared_effect(probe, principal)["verification_state"] == "CANCELLED_BEFORE_EFFECT"
    assert business_api["calls"]["ordinary"] == 0


def test_lockdown_epoch_invalidates_prepared_effect_even_after_lift(accounts, business_api):
    selected = accounts.create("ordinary", "prepared-before-lockdown")
    accounts.approve(selected["id"])
    permit = _prepare(accounts, selected["id"])
    for enabled in (True, False):
        success(accounts.owner.put("/v1/security/lockdown", json={"enabled": enabled, "reason": "test interruption"}))

    with pytest.raises(HTTPException) as rejected:
        accounts.service.execute_prepared_effect(permit, accounts.principal)
    assert rejected.value.status_code == 409
    assert "epoch" in rejected.value.detail
    assert business_api["calls"]["ordinary"] == 0
    _expire(accounts, selected["id"])
    assert accounts.service.reconcile_due(accounts.tenant)
    outcome = success(accounts.workload.get(f"/v1/actions/{selected['id']}"))
    assert outcome["verification_state"] == "CANCELLED_BEFORE_EFFECT"
    assert business_api["calls"]["ordinary"] == 0


def test_legacy_effect_marker_cannot_bypass_epoch_gate(accounts, business_api):
    selected = accounts.create("ordinary", "old-marker")
    accounts.approve(selected["id"])
    _prepare(accounts, selected["id"])
    for enabled in (True, False):
        success(accounts.owner.put("/v1/security/lockdown", json={"enabled": enabled, "reason": "test interruption"}))

    with pytest.raises(psycopg.errors.CheckViolation, match="epoch"):
        with accounts.app.state.db.transaction(accounts.tenant) as conn:
            conn.execute(
                """
                UPDATE action_reconciliation_outbox SET verification_dispatched_at = clock_timestamp()
                WHERE action_id = %s AND verification_dispatched_at IS NULL
                """,
                (selected["id"],),
            )
    with accounts.app.state.db.transaction(accounts.tenant) as conn:
        evidence = conn.execute(
            """
            SELECT a.verification_dispatched_at, b.dispatch_epoch AS bound, g.dispatch_epoch AS current
            FROM action_reconciliation_outbox a
            JOIN verified_effect_authority b ON (b.tenant_id, b.action_id) = (a.tenant_id, a.action_id)
            JOIN organization_dispatch_epochs g ON g.tenant_id = a.tenant_id
            WHERE a.action_id = %s
            """,
            (selected["id"],),
        ).fetchone()
    assert evidence == {"verification_dispatched_at": None, "bound": 0, "current": 2}
    assert business_api["calls"]["ordinary"] == 0


def test_replacement_probe_recovers_committed_write_after_process_exit(accounts, business_api, monkeypatch):
    action = accounts.create("recovery", "abrupt")
    accounts.approve(action["id"])
    command = """
import os
from agentbus.enterprise.actions import ActionService
from agentbus.enterprise.auth import Authentication
from agentbus.enterprise.db import Database
from agentbus.enterprise.effects import BusinessHttpConnector, load_effect_connectors

class CrashAfterRemoteCommit(BusinessHttpConnector):
    def dispatch(self, probe):
        super().dispatch(probe)
        os._exit(47)

database = Database(os.environ["SYNDRA_TEST_EFFECT_DSN"])
database.open()
catalog = load_effect_connectors(os.environ["SYNDRA_TEST_EFFECT_CATALOG"], preview=True)
connector, = catalog.values()
actions = ActionService(database, effect_connectors={
    (connector.tenant, connector.name): CrashAfterRemoteCommit(**connector.model_dump()),
})
principal = Authentication(database, preview=True).identify(os.environ["SYNDRA_TEST_EFFECT_TOKEN"])
actions.execute(principal, os.environ["SYNDRA_TEST_EFFECT_ACTION"])
raise AssertionError("Expected the write process to exit before evidence persistence")
"""
    env = {**os.environ, "SYNDRA_TEST_EFFECT_DSN": accounts.settings.dsn,
           "SYNDRA_TEST_EFFECT_CATALOG": str(accounts.catalog), "SYNDRA_TEST_EFFECT_TOKEN": accounts.credential["token"],
           "SYNDRA_TEST_EFFECT_ACTION": action["id"]}
    child = subprocess.run([sys.executable, "-c", command], env=env, timeout=10, check=False)
    assert child.returncode == 47
    path = f"/v1/actions/{action['id']}"
    assert success(accounts.owner.get(path))["state"] == "DISPATCHED"
    assert accounts.owner.post(path + "/cancel").status_code == 409
    assert business_api["calls"]["recovery"] == 1

    # The first replacement loses its lease before writing any evidence.
    _expire(accounts, action["id"])
    with accounts.app.state.db.transaction(accounts.tenant) as conn:
        stale = claim_probe(conn, accounts.tenant, action["id"])
    assert stale is not None
    _expire(accounts, action["id"])
    monkeypatch.delenv(business_api["entry"]["writer_credential_env"])
    replacement = ActionService(accounts.app.state.db, effect_connectors=accounts.service.effect_connectors)
    assert replacement._observe_prepared_effect(stale)["state"] == "DISPATCHED"
    env.pop(business_api["entry"]["writer_credential_env"])
    env["SYNDRA_TEST_EFFECT_TENANT"] = accounts.tenant
    worker = """
import os
from agentbus.enterprise.actions import ActionService
from agentbus.enterprise.db import Database
from agentbus.enterprise.effects import load_effect_connectors

database = Database(os.environ["SYNDRA_TEST_EFFECT_DSN"])
database.open()
try:
    catalog = load_effect_connectors(os.environ["SYNDRA_TEST_EFFECT_CATALOG"], preview=True)
    assert ActionService(database, effect_connectors=catalog).reconcile_due(os.environ["SYNDRA_TEST_EFFECT_TENANT"])
finally:
    database.close()
"""
    subprocess.run([sys.executable, "-c", worker], env=env, timeout=10, check=True)
    recovered = success(accounts.owner.get(path))
    assert recovered["verification_state"] == "VERIFIED_SUCCESS" and recovered["reconciliation"]["processed_at"]
    assert business_api["calls"]["recovery"] == 1


def test_effect_catalog_requires_pinned_preview_boundary_and_distinct_credentials(tmp_path):
    path = tmp_path / "catalog.json"
    good = {"tenant": "example", "name": "owned-billing", "revision": "1", "origin": "http://127.0.0.1:9876",
            "writer_credential_env": "EXAMPLE_EFFECT_WRITE", "observer_credential_env": "EXAMPLE_EFFECT_READ"}
    path.write_text(json.dumps([good]), encoding="utf-8")
    assert load_effect_connectors(str(path), preview=True)
    for scheme in ("http", "HTTP"):
        path.write_text(json.dumps([{**good, "origin": f"{scheme}://127.0.0.1:9876"}]), encoding="utf-8")
        with pytest.raises(ValueError, match="preview-only origin"):
            load_effect_connectors(str(path), preview=False)
    for invalid in (
        {**good, "origin": "https://untrusted.invalid"},
        {**good, "origin": "http://127.0.0.1:9876/path"},
        {**good, "origin": "http://169.254.169.254"},
        {**good, "observer_credential_env": good["writer_credential_env"]},
    ):
        path.write_text(json.dumps([invalid]), encoding="utf-8")
        with pytest.raises(ValueError, match="Invalid verified connector configuration"):
            load_effect_connectors(str(path), preview=True)


@pytest.mark.parametrize(("boundary", "expected"), [
    ("before-dispatch", "cancelled"), ("after-commit", "succeeded"),
])
def test_connector_workflow_recovers_without_replaying_effect(accounts, business_api, monkeypatch, boundary, expected):
    document = {"reference": "invoice-workflow"}
    definition = success(accounts.owner.put("/v1/runtime/workflow-definitions/invoice-review", json={
        "expected_revision": 0, "name": "Verify an invoice status",
        "steps": [
            {"id": "write", "kind": "action.connector.execute.v1", "approval_role": "approver", "max_attempts": 1},
            {"id": "review", "kind": "digest.verify.v1", "depends_on": ["write"], "max_attempts": 1,
             "payload": {"document": document, "expected_sha256": digest(document)}},
        ],
    }), 201)
    inventory = success(accounts.owner.get("/v1/effect-connectors"))
    assert len(inventory["items"]) == 1
    action = accounts.create("recovery", "workflow-write")
    accounts.approve(action["id"])
    run = success(accounts.workload.post("/v1/runtime/workflow-runs", json={
        "definition_id": "invoice-review", "revision": definition["revision"], "idempotency_key": "invoice-workflow",
        "attempt_budget": 2, "action_bindings": {
            "write": {"action_id": action["id"], "fingerprint": action["fingerprint"]},
        },
    }), 202)
    write = next(step for step in run["steps"] if step["workflow_step"] == "write")
    path = f"/v1/runtime/workflow-runs/{run['id']}"
    assert accounts.outsider.get(path).status_code == 404
    assert accounts.workload.post(f"/v1/actions/{action['id']}/execute").status_code == 409
    success(accounts.reviewer.post(path + "/steps/write/approval", json={
        "fingerprint": write["approval_fingerprint"], "decision": "approve",
    }))
    program = """
import os
from agentbus.enterprise.actions import ActionService
from agentbus.enterprise.db import Database
from agentbus.enterprise.effects import BusinessHttpConnector, load_effect_connectors
from agentbus.enterprise.runtime.store import RuntimeStore
from agentbus.enterprise.runtime.worker import work_once

class CrashAfterCommit(BusinessHttpConnector):
    def dispatch(self, probe):
        super().dispatch(probe)
        os._exit(47)

class CrashBeforeDispatch(ActionService):
    def execute_prepared_effect(self, *args, **kwargs):
        os._exit(46)

db = Database(os.environ["SYNDRA_ENTERPRISE_DSN"])
db.open()
catalog = load_effect_connectors(os.environ["SYNDRA_ENTERPRISE_EFFECT_CONNECTORS"], preview=True)
if os.environ["SYNDRA_TEST_WORKFLOW_BOUNDARY"] == "before-dispatch":
    actions = CrashBeforeDispatch(db, effect_connectors=catalog)
else:
    connector, = catalog.values()
    actions = ActionService(db, effect_connectors={
        (connector.tenant, connector.name): CrashAfterCommit(**connector.model_dump()),
    })
assert work_once(RuntimeStore(db), os.environ["SYNDRA_TEST_WORKFLOW_TENANT"], "interrupted-effect-worker",
                 10, pool="verified-effects", actions=actions)
raise AssertionError("Expected interruption")
"""
    monkeypatch.setenv("SYNDRA_ENTERPRISE_EFFECT_CONNECTORS", str(accounts.catalog))
    monkeypatch.setenv("SYNDRA_ENTERPRISE_PREVIEW", "1")
    monkeypatch.setenv("SYNDRA_ENTERPRISE_WORKER_WAKE", "1")
    result = subprocess.run([sys.executable, "-c", program], env={
        **os.environ, "SYNDRA_ENTERPRISE_DSN": accounts.settings.dsn,
        "SYNDRA_TEST_WORKFLOW_TENANT": accounts.tenant, "SYNDRA_TEST_WORKFLOW_BOUNDARY": boundary,
    }, timeout=15)
    assert result.returncode == (46 if boundary == "before-dispatch" else 47)
    action_path = f"/v1/actions/{action['id']}"
    assert success(accounts.owner.get(action_path))["state"] == "DISPATCHED"
    _expire(accounts, action["id"])
    with psycopg.connect(os.environ["SYNDRA_ENTERPRISE_TEST_ADMIN_DSN"]) as connection:
        connection.execute(
            """
            UPDATE syndra_enterprise.runtime_jobs SET lease_expires_at = clock_timestamp() - interval '1 second'
            WHERE (tenant_id, id) = (%s, %s)
            """, (accounts.tenant, write["id"]),
        )
    monkeypatch.delenv(business_api["entry"]["writer_credential_env"])
    with worker_process(accounts.settings.dsn, accounts.tenant, pool="verified-effects"), worker_process(
        accounts.settings.dsn, accounts.tenant,
    ):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            current = success(accounts.owner.get(path))
            if current["status"] != "running":
                break
            time.sleep(0.1)
        else:
            pytest.fail("The replacement workers did not settle the connector workflow")
    assert current["status"] == expected
    persisted = success(accounts.owner.get(action_path))
    assert persisted["verification_state"] == (
        "CANCELLED_BEFORE_EFFECT" if boundary == "before-dispatch" else "VERIFIED_SUCCESS"
    )
    assert business_api["calls"]["recovery"] == (0 if boundary == "before-dispatch" else 1)
    assert success(accounts.owner.get(action_path + "/receipt"))["sha256"]


def _check_single_target_write(business, operation_id):
    with sqlite3.connect(business["database"]) as target:
        assert target.execute(
            "SELECT operation_id, expected_revision, revision, result FROM operations WHERE invoice='lost'"
        ).fetchall() == [(operation_id, 0, 1, "applied")]
        assert target.execute(
            "SELECT operation_id, revision, status FROM history WHERE invoice='lost'"
        ).fetchall() == [(operation_id, 1, "approved")]
    assert business["calls"]["lost"] == 1


def _background_traffic(accounts, stop, counts):
    while not stop.is_set():
        success(accounts.owner.get("/v1/observability/summary"))
        counts["summary"] += 1
        result = success(accounts.workload.post("/v1/actions/evaluate", json=_form(
            accounts.agent, "ordinary", "background-" + str(counts["summary"]),
        )))
        assert result["decision"] == "REQUIRE_APPROVAL"
        counts["evaluated"] += 1
        stop.wait(0.1)


@pytest.mark.parametrize("fault", ["kill", "isolate"])
def test_effect_recovery_under_authenticated_traffic(accounts, business_api, monkeypatch, tmp_path, fault):
    """Kill or isolate the actual writer between lost commit response and independent observation."""
    document = {"review": "verified-effect"}
    definition = success(accounts.owner.put("/v1/runtime/workflow-definitions/recovery-load", json={
        "expected_revision": 0, "name": "Observe an interrupted write",
        "steps": [
            {"id": "write", "kind": "action.connector.execute.v1", "approval_role": "approver", "max_attempts": 1},
            {"id": "review", "kind": "digest.verify.v1", "depends_on": ["write"], "max_attempts": 1,
             "payload": {"document": document, "expected_sha256": digest(document)}},
        ],
    }), 201)
    action = accounts.create("lost", "recovery-write")
    accounts.approve(action["id"])
    run = success(accounts.workload.post("/v1/runtime/workflow-runs", json={
        "definition_id": "recovery-load", "revision": definition["revision"], "idempotency_key": "recover-operation",
        "attempt_budget": 2, "action_bindings": {
            "write": {"action_id": action["id"], "fingerprint": action["fingerprint"]},
        },
    }), 202)
    path = f"/v1/runtime/workflow-runs/{run['id']}"
    step = next(item for item in run["steps"] if item["workflow_step"] == "write")
    success(accounts.reviewer.post(path + "/steps/write/approval", json={
        "fingerprint": step["approval_fingerprint"], "decision": "approve",
    }))
    marker = tmp_path / "barrier.json"
    program = Path(__file__).with_name("effect_barrier_worker.py").read_text(encoding="utf-8")
    monkeypatch.setenv("SYNDRA_ENTERPRISE_EFFECT_CONNECTORS", str(accounts.catalog))
    monkeypatch.setenv("SYNDRA_ENTERPRISE_PREVIEW", "1")
    env = {
        **os.environ, "SYNDRA_ENTERPRISE_DSN": accounts.settings.dsn,
        "SYNDRA_TEST_WORKFLOW_TENANT": accounts.tenant, "SYNDRA_TEST_BARRIER": str(marker),
    }
    env.pop("SYNDRA_ENTERPRISE_TEST_ADMIN_DSN", None)
    counts = Counter()
    stop = threading.Event()
    began = time.monotonic()
    with ThreadPoolExecutor(max_workers=1) as pool, subprocess.Popen(
        [sys.executable, "-c", program], stdin=subprocess.PIPE, env=env,
    ) as original:
        traffic = pool.submit(_background_traffic, accounts, stop, counts)
        try:
            while not marker.exists():
                assert original.poll() is None and time.monotonic() - began < 15
                time.sleep(0.05)
            boundary = json.loads(marker.read_bytes())
            assert boundary["action_id"] == action["id"] and boundary["job_id"] == step["id"]
            operation = boundary["operation_id"]
            _check_single_target_write(business_api, operation)
            observed_before = counts["evaluated"]
            assert observed_before > 0
            assert original.poll() is None
            if fault == "kill":
                original.kill()
                assert original.wait(timeout=5) != 0
            action_path = "/v1/actions/" + action["id"]
            assert success(accounts.owner.get(action_path))["state"] == "DISPATCHED"
            assert success(accounts.owner.get(path))["status"] == "running"

            # Replacements get no writer credential. Allow both leases to expire
            # naturally, with no direct edits to clocks, authority or job state.
            monkeypatch.delenv(business_api["entry"]["writer_credential_env"])
            with worker_process(accounts.settings.dsn, accounts.tenant, pool="verified-effects"), worker_process(
                accounts.settings.dsn, accounts.tenant,
            ):
                deadline = time.monotonic() + 35
                while (current := success(accounts.owner.get(path)))["status"] == "running":
                    assert time.monotonic() < deadline
                    time.sleep(0.1)
            assert current["status"] == "succeeded"
            settled = {item["workflow_step"]: item for item in current["steps"]}
            assert settled["write"]["result"]["action_id"] == action["id"]
            assert settled["write"]["result"]["verification_state"] == "VERIFIED_SUCCESS"
            assert settled["review"]["result"]["match"] is True
            with accounts.app.state.db.transaction(accounts.tenant) as conn:
                outbox = conn.execute(
                    "SELECT verification_fence, processed_at FROM action_reconciliation_outbox WHERE action_id=%s",
                    (action["id"],),
                ).fetchone()
            assert outbox["processed_at"] and outbox["verification_fence"] > boundary["fence"]
            receipt = success(accounts.owner.get(action_path + "/receipt"))
            assert receipt["sha256"] == digest_json(receipt["receipt"])
            assert receipt["receipt"]["observation"]["operation_id"] == operation
            if fault == "isolate":
                assert original.poll() is None
                original.communicate(input=b"R", timeout=10)
                assert original.returncode == 0
                assert success(accounts.owner.get(path))["steps"] == current["steps"]
                assert success(accounts.owner.get(action_path + "/receipt")) == receipt
            _check_single_target_write(business_api, operation)
            assert counts["evaluated"] > observed_before
        finally:
            stop.set()
            if original.poll() is None:
                original.kill()
            traffic.result(timeout=15)
    print("recovery-drill", json.dumps({
        "fault": fault, "operation": operation, "target_calls": business_api["calls"]["lost"],
        "revision_history_rows": 1, "fence": [boundary["fence"], outbox["verification_fence"]],
        "traffic_before_fault": observed_before, "traffic": counts, "receipt_sha256": receipt["sha256"],
        "elapsed_seconds": round(time.monotonic() - began, 3),
    }))
