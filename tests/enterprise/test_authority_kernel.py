"""Restricted PostgreSQL races for the mixed-version authority boundary."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Barrier, Event
from time import monotonic, sleep

import pytest
from test_control_plane import action, add_agent, add_member, client, create_app, network_app, psycopg, success, tenants
from fastapi import HTTPException
from psycopg.rows import dict_row

from agentbus.enterprise.audit import append_event, lock_organization, verify_events
from agentbus.enterprise.authority import dispatch_epoch, lock_shared_organization
from agentbus.enterprise.db import Database


def _blocked_by(conn, pid: int) -> set[int]:
    deadline = monotonic() + 2
    while monotonic() < deadline:
        blockers = conn.execute("SELECT pg_blocking_pids(%s)", (pid,)).fetchone()[0]
        if blockers:
            return set(blockers)
        sleep(0.01)
    pytest.fail("Expected the conflicting authority transaction to wait")


def test_shared_grants_overlap_and_serialize_late_audit_with_legacy_writer(tenants):
    (alpha, beta), settings = tenants
    tenant = alpha["tenant_id"]
    db = Database(settings.dsn, max_size=4)
    db.open()
    participants: Queue[int] = Queue()
    writers: Queue[int] = Queue()
    release = Event()

    def grant(kind):
        with db.transaction(tenant) as conn:
            assert lock_shared_organization(conn, tenant)["enabled"]
            assert lock_shared_organization(conn, beta["tenant_id"]) is None
            participants.put(conn.info.backend_pid)
            assert release.wait(4)
            return append_event(conn, tenant, "owner", kind, tenant, {})["sequence"]

    def legacy_writer():
        with db.transaction(tenant) as conn:
            writers.put(conn.info.backend_pid)
            assert lock_organization(conn, tenant)["enabled"]
            return append_event(conn, tenant, "owner", "test.legacy_write", tenant, {})["sequence"]

    try:
        with db.transaction(tenant) as conn:
            initial = conn.execute("SELECT audit_sequence, audit_digest FROM organizations").fetchone()
        with ThreadPoolExecutor(max_workers=3) as executor, psycopg.connect(settings.dsn, autocommit=True) as observer:
            one = executor.submit(grant, "test.shared_one")
            two = executor.submit(grant, "test.shared_two")
            try:
                compatible = {participants.get(timeout=4), participants.get(timeout=4)}
                assert len(compatible) == 2
                legacy = executor.submit(legacy_writer)
                assert _blocked_by(observer, writers.get(timeout=4)) & compatible
            finally:
                release.set()
            first, second, last = one.result(timeout=6), two.result(timeout=6), legacy.result(timeout=6)
        assert {first, second} == {initial["audit_sequence"] + 1, initial["audit_sequence"] + 2}
        assert last == initial["audit_sequence"] + 3
        with db.transaction(tenant) as conn:
            events = conn.execute(
                "SELECT * FROM audit_events WHERE sequence > %s ORDER BY sequence", (initial["audit_sequence"],),
            ).fetchall()
        assert [event["sequence"] for event in events] == list(range(last - 2, last + 1))
        assert verify_events(events, after=initial["audit_sequence"], previous_digest=initial["audit_digest"])
    finally:
        db.close()


def test_shared_dispatch_reads_latest_after_waiting_for_lockdown(tenants):
    (alpha, _), settings = tenants
    tenant = alpha["tenant_id"]
    db = Database(settings.dsn, max_size=2)
    db.open()
    connection_id: Queue[int] = Queue()

    def proposed_grant():
        with db.transaction(tenant) as conn:
            connection_id.put(conn.info.backend_pid)
            authority = lock_shared_organization(conn, tenant)
            return authority, dispatch_epoch(conn, tenant)

    try:
        with ThreadPoolExecutor(max_workers=1) as executor, psycopg.connect(settings.dsn, autocommit=True) as observer:
            with db.transaction(tenant) as writer:
                assert lock_organization(writer, tenant)["enabled"]
                assert dispatch_epoch(writer, tenant) == 0
                writer.execute("UPDATE organizations SET action_lockdown = true WHERE id = %s", (tenant,))
                waiting = executor.submit(proposed_grant)
                assert writer.info.backend_pid in _blocked_by(observer, connection_id.get(timeout=4))
            authority, epoch = waiting.result(timeout=6)
            assert authority["enabled"] and authority["action_lockdown"] and epoch == 1
    finally:
        db.close()


def test_concurrent_exact_dispatch_consumes_one_action_and_meter(tenants):
    (alpha, _), settings = tenants
    with network_app(settings) as one, network_app(settings) as two:
        with client(one, alpha["credential"]["token"]) as owner:
            reviewer_token = add_member(owner, "reviewer", "approver")
            operation = "review.preview"
            agent, credential = add_agent(owner, operation)
            success(owner.post("/v1/policies", json={"rules": [{
                "name": "Owned action", "operation": operation, "effect": "REQUIRE_APPROVAL",
                "resource": "owned:preview", "approval_stages": [{"role": "approver"}],
            }]}), 201)
            with (
                client(one, credential["token"]) as first,
                client(two, credential["token"]) as second,
                client(one, reviewer_token) as reviewer,
            ):
                pending = success(first.post(
                    "/v1/actions/submit", json=action(agent, operation, "one", resource="owned:preview"),
                ))
                path = f"/v1/actions/{pending['id']}"
                approved = success(reviewer.post(f"{path}/approvals", json={"decision": "approve"}))
                assert approved["state"] == "READY" and approved["fingerprint"] == pending["fingerprint"]
                at_gate = Barrier(2)

                def dispatch(call):
                    at_gate.wait(timeout=4)
                    return call.post(f"{path}/dispatch")

                with ThreadPoolExecutor(max_workers=2) as executor:
                    responses = list(executor.map(dispatch, (first, second)))
                assert sorted(response.status_code for response in responses) == [200, 409]
                assert success(first.get(path))["state"] == "DISPATCHED"
        with psycopg.connect(settings.dsn, row_factory=dict_row) as db:
            db.execute("SELECT set_config('syndra.tenant_id', %s, true)", (alpha["tenant_id"],))
            assert db.execute("SELECT dispatched FROM syndra_enterprise.enterprise_dispatch_meter").fetchone()["dispatched"] == 1
            grants = db.execute(
                "SELECT details FROM syndra_enterprise.audit_events WHERE kind = 'action.dispatch_permitted' AND target_id = %s",
                (pending["id"],),
            ).fetchall()
        assert grants == [{"details": {"channel": "external", "authority_epoch": 0}}]


def test_concurrent_submission_reuses_identity_and_reserves_one_quota_unit(tenants):
    (alpha, _), settings = tenants
    with network_app(settings) as one, network_app(settings) as two:
        with client(one, alpha["credential"]["token"]) as owner:
            operation = "review.preview"
            agent, credential = add_agent(owner, operation)
            success(owner.post("/v1/policies", json={"rules": [
                {"name": "Owned action", "operation": operation, "effect": "ALLOW"},
            ]}), 201)
            success(owner.patch("/v1/usage", json={"monthly_action_limit": 1}))
        form = action(agent, operation, "same-key", resource="owned:preview")
        start = Barrier(2)

        def submit(origin):
            with client(origin, credential["token"]) as workload:
                start.wait(timeout=4)
                return success(workload.post("/v1/actions/submit", json=form))

        with ThreadPoolExecutor(max_workers=2) as executor:
            first, second = executor.map(submit, (one, two))
        assert first["id"] == second["id"] and first["fingerprint"] == second["fingerprint"]
        with client(one, credential["token"]) as workload:
            assert workload.post("/v1/actions/submit", json={**form, "resource": "owned:other"}).status_code == 409
            assert workload.post("/v1/actions/submit", json={**form, "idempotency_key": "new"}).status_code == 429
        with psycopg.connect(settings.dsn, row_factory=dict_row) as db:
            db.execute("SELECT set_config('syndra.tenant_id', %s, true)", (alpha["tenant_id"],))
            assert db.execute("SELECT actions FROM syndra_enterprise.monthly_usage").fetchone()["actions"] == 1
            assert db.execute("SELECT count(*) AS total FROM syndra_enterprise.actions").fetchone()["total"] == 1
            event = db.execute("SELECT count(*) AS total FROM syndra_enterprise.audit_events WHERE kind = 'action.submitted'")
            assert event.fetchone()["total"] == 1


def test_dispatch_rechecks_stale_identity_after_credential_revocation(tenants):
    (alpha, _), settings = tenants
    app = create_app(settings)
    with network_app(app) as url, client(url, alpha["credential"]["token"]) as owner:
        operation = "review.preview"
        agent, credential = add_agent(owner, operation)
        success(owner.post("/v1/policies", json={"rules": [
            {"name": "Owned action", "operation": operation, "effect": "ALLOW"},
        ]}), 201)
        with client(url, credential["token"]) as workload:
            pending = success(workload.post(
                "/v1/actions/submit", json=action(agent, operation, "revocation", resource="owned:preview"),
            ))
        prior = app.state.auth.identify(credential["token"])
        success(owner.delete(f"/v1/agents/{agent}/credentials/{credential['id']}"), 204)
        with pytest.raises(HTTPException) as denied:
            app.state.actions.dispatch(prior, pending["id"], channel="external")
        assert denied.value.status_code == 401
        assert success(owner.get(f"/v1/actions/{pending['id']}"))["state"] == "READY"
        events = success(owner.get("/v1/audit/export"))["events"]
        assert not any(event["kind"] == "action.dispatch_permitted" for event in events)
