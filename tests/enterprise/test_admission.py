from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from threading import Barrier, Event

import anyio
import pytest
from fastapi.testclient import TestClient

from agentbus.enterprise import admission
from agentbus.enterprise.admission import AdmissionBoundary, AdmissionController, AdmissionSettings
from agentbus.enterprise.app import Actor, create_app
from test_control_plane import tenants  # noqa: F401


def test_gradient_decreases_on_latency_pressure_under_hard_bounds():
    settings = AdmissionSettings(mode="adaptive", minimum=4, initial=12, maximum=16, tenant_limit=8)
    controller = AdmissionController(settings)

    def sample(seconds):
        for _ in range(32):
            lease = controller.begin(control=False, start=1, deadline=None)
            assert lease is not None
            assert controller.identify(lease, "first", 1) is None
            controller.end(lease, seconds)

    sample(0.01)
    assert controller.limit == 12
    sample(0.50)
    assert settings.minimum <= controller.limit < settings.initial

    for _ in range(3):
        sample(0.50)
        assert settings.minimum <= controller.limit <= settings.maximum


@pytest.mark.parametrize(("mode", "ended", "duration"), [
    ("adaptive", True, 1.2),
    ("adaptive", False, None),
    ("fixed", True, 0.01),
])
def test_progress_response_samples_occupied_time_only_after_body_completion(monkeypatch, mode, ended, duration):
    controller = AdmissionController(AdmissionSettings(mode=mode))
    observed = []
    clock = [0.0]
    monkeypatch.setattr(admission, "monotonic", lambda: clock[0])
    monkeypatch.setattr(controller, "_observe", observed.append)

    async def app(scope, receive, send):
        assert admission.identify_tenant(scope, "owned-tenant") is None
        clock[0] = 0.01
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"text/event-stream; charset=utf-8")]})
        await send({"type": "http.response.body", "body": b"data: progress\n\n", "more_body": True})
        clock[0] = 1.2
        if ended:
            await send({"type": "http.response.body", "body": b"data: complete\n\n"})

    async def sink(_message):
        pass

    async def run():
        await AdmissionBoundary(app, controller)({"type": "http", "path": "/v1/mcp/example",
                                                  "method": "POST", "headers": []}, None, sink)

    anyio.run(run)
    assert observed == ([] if duration is None else [duration])
    assert controller.occupancy(None)["execution"] == 0


def test_admission_budget_expires_during_authentication():
    controller = AdmissionController(AdmissionSettings(mode="fixed"))
    late = controller.begin(control=False, start=1, deadline=1.002)
    assert late is not None
    assert controller.identify(late, "first", 1.003) == "deadline"
    controller.end(late, None)
    fresh = controller.begin(control=False, start=1, deadline=2)
    assert fresh is not None and controller.identify(fresh, "first", 1.004) is None
    controller.end(fresh, 0.005)


def test_authenticated_tenant_bulkhead_and_control_while_execution_is_occupied(tenants):
    (alpha, beta), settings = tenants
    mode = AdmissionSettings(mode="fixed", minimum=2, initial=4, maximum=4, tenant_limit=2, control_limit=2)
    app = create_app(replace(settings, admission=mode))
    arrived = Barrier(3)
    release = Event()
    first = {"Authorization": "Bearer " + alpha["credential"]["token"]}
    second = {"Authorization": "Bearer " + beta["credential"]["token"]}

    @app.get("/fixture/pause")
    async def wait(actor: Actor):
        await anyio.to_thread.run_sync(lambda: arrived.wait(timeout=3))
        await anyio.to_thread.run_sync(lambda: release.wait(timeout=5))
        return {"tenant": actor.tenant_id}

    with TestClient(app) as http, ThreadPoolExecutor(max_workers=2) as threads:
        busy = [threads.submit(http.get, "/fixture/pause", headers=first) for _ in range(2)]
        try:
            arrived.wait(timeout=4)
            assert http.get("/v1/me", headers={**first, "X-Syndra-Organization": beta["tenant_id"]}).status_code == 401
            refused = http.get("/v1/me", headers=first)
            assert refused.status_code == 429 and refused.headers["X-Syndra-Admission"] == "tenant"
            assert refused.headers["Retry-After"] == "1"
            assert http.get("/v1/me", headers=second).json()["tenant_id"] == beta["tenant_id"]
            lock = http.put("/v1/security/lockdown", headers=first, json={"enabled": True, "reason": "test isolation"})
            assert lock.status_code == 200, lock.text
        finally:
            release.set()
        assert all(item.result(timeout=5).json()["tenant"] == alpha["tenant_id"] for item in busy)
        assert http.get("/v1/security/lockdown", headers=first).json()["enabled"] is True


def test_control_reuses_reserved_connections_under_execution_pool_exhaustion(tenants):
    (alpha, _), settings = tenants
    app = create_app(replace(settings, admission=AdmissionSettings(mode="fixed")))
    auth = {"Authorization": "Bearer " + alpha["credential"]["token"]}

    with TestClient(app) as http:
        with ExitStack() as occupied:
            db = app.state.db
            for _ in range(db.pool.max_size):
                occupied.enter_context(db.pool.connection())
            assert db.pool.get_stats()["pool_available"] == 0
            assert db.pool.max_size + db.control_pool.max_size == 12
            assert http.get("/readyz").status_code == 200
            response = http.put("/v1/security/lockdown", headers=auth, json={"enabled": True, "reason": "test pool"})
            assert response.status_code == 200, response.text
        assert http.get("/v1/security/lockdown", headers=auth).json()["enabled"] is True
