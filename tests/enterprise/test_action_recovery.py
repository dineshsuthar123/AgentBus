"""Exercise durable recovery and enforcement against the restricted PostgreSQL role."""

from __future__ import annotations

import os
import subprocess
import sys
import time

from test_control_plane import action, add_agent, client, network_app, success, tenants  # noqa: F401

from agentbus.enterprise.actions import ActionService
from agentbus.enterprise.app import create_app

COUNTER = "postgres.counter.set"


def policy(operation):
    return {"rules": [{"name": "Permit qualified operation", "effect": "ALLOW", "operation": operation}]}


def test_worker_reconciles_committed_counter_after_observer_failure(tenants, monkeypatch):
    (alpha, beta), settings = tenants
    app = create_app(settings)
    service = app.state.actions
    observe = service._observe_counter
    fail_calls = []

    def fail_once(tenant, action_id, resource, form, *, applied):
        fail_calls.append(action_id)
        if len(fail_calls) == 1:
            raise RuntimeError("Injected interruption after durable counter commit")
        return observe(tenant, action_id, resource, form, applied=applied)

    monkeypatch.setattr(service, "_observe_counter", fail_once)
    with network_app(app) as url, client(url, alpha["credential"]["token"]) as owner, client(url, beta["credential"]["token"]) as outsider:
        agent, credential = add_agent(owner, COUNTER)
        success(owner.post("/v1/policies", json=policy(COUNTER)), 201)
        with client(url, credential["token"]) as workload:
            first = success(workload.post("/v1/actions/submit", json=action(
                agent, COUNTER, "outbox-first", arguments={"expected_revision": 0, "value": 42},
            )))
            first_url = f"/v1/actions/{first['id']}"
            assert workload.post(first_url + "/execute").status_code == 500
            first = success(owner.get(first_url))
            assert first["state"] == "DISPATCHED" and first["reconciliation"]["processed_at"] is None
            assert outsider.get(first_url).status_code == 404

            second = success(workload.post("/v1/actions/submit", json=action(
                agent, COUNTER, "outbox-second", arguments={"expected_revision": 1, "value": 43},
            )))
            assert success(workload.post(f"/v1/actions/{second['id']}/execute"))["verification_state"] == "VERIFIED_SUCCESS"
            assert success(owner.get("/v1/counters/sample"))["revision"] == 2

            env = {**os.environ, "SYNDRA_ENTERPRISE_DSN": settings.dsn,
                   "SYNDRA_ENTERPRISE_WORKER_TENANTS": alpha["tenant_id"]}
            with subprocess.Popen([sys.executable, "-m", "agentbus.enterprise.runtime.worker"], env=env) as worker:
                try:
                    deadline = time.monotonic() + 12
                    while time.monotonic() < deadline:
                        recovered = success(owner.get(first_url))
                        if recovered["state"] == "COMPLETED":
                            break
                        time.sleep(0.2)
                    else:
                        raise AssertionError("Reconciliation worker did not recover dispatch")
                finally:
                    worker.terminate()
                    worker.wait(timeout=10)
            assert recovered["verification_state"] == "VERIFIED_SUCCESS"
            assert recovered["observation"]["revision"] == 1
            assert recovered["observation"]["current_state_matches"] is False
            assert recovered["reconciliation"]["processed_at"]
            assert success(owner.get("/v1/counters/sample"))["revision"] == 2
            assert workload.post(first_url + "/execute").status_code == 409


def test_overdue_unobserved_dispatch_stays_uncertain(tenants):
    (alpha, _), settings = tenants
    app = create_app(settings)
    tenant = alpha["tenant_id"]
    with network_app(app) as url, client(url, alpha["credential"]["token"]) as owner:
        agent, credential = add_agent(owner, "external.update")
        success(owner.post("/v1/policies", json=policy("external.update")), 201)
        with client(url, credential["token"]) as workload:
            result = success(workload.post("/v1/actions/submit", json=action(agent, "external.update", "expired")))
            path = f"/v1/actions/{result['id']}"
            assert success(workload.post(path + "/dispatch"))["state"] == "DISPATCHED"
            assert app.state.actions.reconcile_due(tenant) is False
            # Advance a disposable event's deadline without stalling the suite for ten minutes.
            import psycopg

            with psycopg.connect(os.environ["SYNDRA_ENTERPRISE_TEST_ADMIN_DSN"]) as admin:
                admin.execute(
                    """
                    UPDATE syndra_enterprise.action_reconciliation_outbox
                    SET available_at = clock_timestamp() - interval '1 second'
                    WHERE tenant_id = %s AND action_id = %s
                    """,
                    (tenant, result["id"]),
                )
            assert app.state.actions.reconcile_due(tenant) is True
            assert ActionService(app.state.db).reconcile_due(tenant) is False
            detail = success(workload.get(path))
            assert detail["verification_state"] == "UNCERTAIN"
            assert detail["observation"]["source"] == "dispatch.timeout"
            assert workload.post(path + "/dispatch").status_code == 409
            assert workload.post(path + "/complete", json={"reported": {}}).status_code == 409


def test_lockdown_and_intersecting_dispatch_budgets(tenants):
    (alpha, beta), settings = tenants
    with network_app(settings) as url, client(url, alpha["credential"]["token"]) as owner, client(url, beta["credential"]["token"]) as outsider:
        agent, credential = add_agent(owner, "external.update")
        success(owner.post("/v1/policies", json=policy("external.update")), 201)
        ceiling = {"monthly_limit": 10}
        scoped = {"project": "default", "environment": "test", "operation": "external.update", "monthly_limit": 1}
        hard = success(owner.put("/v1/dispatch-budgets", json=scoped))
        broad = success(owner.put("/v1/dispatch-budgets", json=ceiling))
        assert success(outsider.get("/v1/dispatch-budgets"))["items"] == []
        with client(url, credential["token"]) as workload:
            jobs = [
                success(workload.post("/v1/actions/submit", json=action(agent, "external.update", key)))["id"]
                for key in ("budget-first", "budget-second")
            ]
            assert workload.put("/v1/security/lockdown", json={"enabled": True, "reason": "test"}).status_code == 403
            success(owner.put("/v1/security/lockdown", json={"enabled": True, "reason": "Contain incident"}))
            assert success(outsider.get("/v1/security/lockdown"))["enabled"] is False
            assert workload.post(f"/v1/actions/{jobs[0]}/dispatch").status_code == 423
            success(owner.put("/v1/security/lockdown", json={"enabled": False, "reason": "Incident resolved"}))
            assert workload.post(f"/v1/actions/{jobs[0]}/dispatch").status_code == 200
            assert workload.post(f"/v1/actions/{jobs[1]}/dispatch").status_code == 429
            assert success(owner.get(f"/v1/actions/{jobs[1]}"))["state"] == "READY"
            usage = {row["id"]: row["used"] for row in success(owner.get("/v1/dispatch-budgets"))["items"]}
            assert usage == {hard["id"]: 1, broad["id"]: 1}
            success(owner.put("/v1/dispatch-budgets", json={**scoped, "monthly_limit": 2}))
            assert workload.post(f"/v1/actions/{jobs[1]}/dispatch").status_code == 200
            usage = {row["id"]: row["used"] for row in success(owner.get("/v1/dispatch-budgets"))["items"]}
            assert usage == {hard["id"]: 2, broad["id"]: 2}
