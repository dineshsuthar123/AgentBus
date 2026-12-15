"""Real PostgreSQL and API tests against an explicitly disposable database."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from queue import Empty, Queue
from uuid import uuid4

import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("psycopg_pool")
pytest.importorskip("jwt")
from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from agentbus.enterprise.__main__ import bootstrap
from agentbus.enterprise.app import create_app
from agentbus.enterprise.config import Settings
from agentbus.enterprise.db import migrate
from agentbus.enterprise.runtime.models import digest
from agentbus.enterprise.runtime.store import RuntimeStore


@dataclass(frozen=True)
class RuntimeFixture:
    client: TestClient
    create_tenant: object
    dsn: str = field(repr=False)


@pytest.fixture(scope="module")
def enterprise_runtime():
    admin_dsn = os.getenv("SYNDRA_ENTERPRISE_TEST_ADMIN_DSN")
    service_dsn = os.getenv("SYNDRA_ENTERPRISE_TEST_DSN")
    if not admin_dsn or not service_dsn:
        pytest.skip("Set SYNDRA_ENTERPRISE_TEST_{ADMIN_DSN,DSN} to an isolated PostgreSQL database.")
    migrate(admin_dsn)

    def create_tenant():
        tenant = f"runtime-{uuid4().hex}"
        with psycopg.connect(admin_dsn, row_factory=dict_row, autocommit=True) as conn:
            result = bootstrap(conn, tenant, "Runtime integration tenant", "owner", 3600)
        return tenant, {"Authorization": f"Bearer {result['credential']['token']}"}

    with TestClient(create_app(Settings(service_dsn, preview=True))) as client:
        yield RuntimeFixture(client, create_tenant, service_dsn)


def request_payload(key: str, *, document=None, priority=0, attempts=3):
    document = {"shipment": "pune", "invoice": 1e20, "amount": 42.50, "approved": True} if document is None else document
    return {
        "kind": "digest.verify.v1",
        "payload": {"document": document, "expected_sha256": digest(document)},
        "idempotency_key": key,
        "priority": priority,
        "max_attempts": attempts,
    }


def submit(client, headers, key, **fields):
    response = client.post("/v1/runtime/jobs", json=request_payload(key, **fields), headers=headers)
    assert response.status_code == 202, response.text
    return response.json()


@contextmanager
def worker_process(dsn, tenant, *, mode=None, trace_endpoint=None, pool="default"):
    env = {
        **os.environ,
        "SYNDRA_ENTERPRISE_DSN": dsn,
        "SYNDRA_ENTERPRISE_WORKER_TENANTS": tenant,
        "SYNDRA_ENTERPRISE_WORKER_POOL": pool,
    }
    if trace_endpoint:
        env["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] = trace_endpoint
        env["OTEL_EXPORTER_OTLP_TRACES_COMPRESSION"] = "none"
        env["OTEL_BSP_SCHEDULE_DELAY"] = "100"
    if mode == "claim_then_interrupt":
        program = [
            "-c",
            "import os; from agentbus.enterprise.db import Database; "
            "from agentbus.enterprise.runtime.store import RuntimeStore; "
            "db=Database(os.environ['SYNDRA_ENTERPRISE_DSN']); db.open(); "
            "assert RuntimeStore(db).claim(os.environ['SYNDRA_ENTERPRISE_WORKER_TENANTS'], "
            "'interrupted-worker', 1, pool=os.environ['SYNDRA_ENTERPRISE_WORKER_POOL']); "
            "os._exit(7)",
        ]
    else:
        program = ["-m", "agentbus.enterprise.runtime.worker"]
    with subprocess.Popen([sys.executable, *program], env=env) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=10)


def wait_for_terminal(client, headers, job_id, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = client.get(f"/v1/runtime/jobs/{job_id}", headers=headers)
        assert response.status_code == 200, response.text
        row = response.json()
        if row["status"] not in {"queued", "running"}:
            return row
        time.sleep(0.1)
    pytest.fail("runtime job failed to reach a terminal state in time")


def test_runtime_worker_process_recovery_and_tenant_isolation(enterprise_runtime):
    client, create_tenant, dsn = enterprise_runtime.client, enterprise_runtime.create_tenant, enterprise_runtime.dsn
    tenant, owner = create_tenant()
    _, foreign = create_tenant()
    capabilities = client.get("/v1/runtime/capabilities", headers=owner)
    assert capabilities.status_code == 200
    assert capabilities.json()["hosted_execution_available"] is False

    job = submit(client, owner, "digest-retry-key")
    assert client.get(f"/v1/runtime/jobs/{job['id']}", headers=foreign).status_code == 404
    assert client.post(f"/v1/runtime/jobs/{job['id']}/cancel", headers=foreign).status_code == 404
    assert client.get("/v1/runtime/jobs", headers=foreign).json() == {"items": []}

    with worker_process(dsn, tenant, mode="claim_then_interrupt") as interrupted:
        assert interrupted.wait(timeout=10) == 7
    with worker_process(dsn, tenant):
        outcome = wait_for_terminal(client, owner, job["id"])
    assert outcome["status"] == "succeeded"
    assert outcome["result"]["match"] is True
    assert [row["status"] for row in outcome["attempts"]] == ["retry", "succeeded"]
    assert [row["fence"] for row in outcome["attempts"]] == [1, 2]
    assert outcome["attempts"][0]["error_code"] == "WORKER_LEASE_EXPIRED"
    assert "payload" not in outcome


def test_runtime_queue_concurrency_pause_and_priority(enterprise_runtime):
    client, create_tenant = enterprise_runtime.client, enterprise_runtime.create_tenant
    tenant, owner = create_tenant()
    settings = {"paused": False, "max_queued": 2, "max_running": 1}
    assert client.put("/v1/runtime/settings", json=settings, headers=owner).status_code == 200

    def enqueue(_):
        return client.post("/v1/runtime/jobs", json=request_payload("concurrent-key"), headers=owner)

    with ThreadPoolExecutor(max_workers=8) as workers:
        responses = list(workers.map(enqueue, range(8)))
    assert {response.status_code for response in responses} == {202}
    low_id, = {response.json()["id"] for response in responses}

    changed = client.post(
        "/v1/runtime/jobs", json=request_payload("concurrent-key", document={}), headers=owner
    )
    assert changed.status_code == 409
    assert changed.json()["detail"] == "JOB_IDEMPOTENCY_CONFLICT"
    high = submit(client, owner, "priority-key", priority=100)
    overflow = client.post("/v1/runtime/jobs", json=request_payload("overflow-key"), headers=owner)
    assert overflow.status_code == 429

    store = RuntimeStore(client.app.state.db)
    claim = store.claim(tenant, "test-worker-1", 10)
    assert claim is not None and claim.job_id == high["id"]
    assert store.claim(tenant, "test-worker-2", 10) is None
    assert store.heartbeat(claim, 10)

    cancelled = client.post(f"/v1/runtime/jobs/{claim.job_id}/cancel", headers=owner)
    assert cancelled.status_code == 200
    assert cancelled.json()["cancel_requested"] is True
    assert not store.heartbeat(claim, 10)
    assert store.finish(claim)
    assert client.get(f"/v1/runtime/jobs/{claim.job_id}", headers=owner).json()["status"] == "cancelled"

    settings["paused"] = True
    assert client.put("/v1/runtime/settings", json=settings, headers=owner).status_code == 200
    assert store.claim(tenant, "test-worker-3", 10) is None
    duplicate = enqueue(0)
    assert duplicate.status_code == 202 and duplicate.json()["id"] == low_id
    paused = client.post("/v1/runtime/jobs", json=request_payload("paused-key-1"), headers=owner)
    assert paused.status_code == 409 and paused.json()["detail"] == "RUNTIME_PAUSED"


def test_runtime_uncertain_effect_is_never_replayed(enterprise_runtime):
    client, create_tenant = enterprise_runtime.client, enterprise_runtime.create_tenant
    tenant, owner = create_tenant()
    job = submit(client, owner, "uncertain-job-key")
    store = RuntimeStore(client.app.state.db)
    claim = store.claim(tenant, "test-worker-1", 1)
    assert claim is not None and claim.job_id == job["id"]
    assert store.mark_effect_started(claim)
    assert not store.mark_effect_started(claim)
    time.sleep(1.15)
    assert store.claim(tenant, "test-worker-2", 1) is None
    assert not store.finish(claim, observed=True)
    assert not store.heartbeat(claim, 1)
    assert not store.mark_effect_started(claim)
    assert store.claim(tenant, "test-worker-3", 1) is None
    result = client.get(f"/v1/runtime/jobs/{job['id']}", headers=owner).json()
    assert result["status"] == "uncertain"
    assert [row["status"] for row in result["attempts"]] == ["uncertain"]

    # Let the denied mutation unwind the actual transaction before checking
    # its exception. A failed transaction cannot run remote_apply precommit SQL.
    with pytest.raises(psycopg.errors.InsufficientPrivilege), client.app.state.db.transaction(tenant) as conn:
        conn.execute("UPDATE runtime_attempts SET status = 'succeeded' WHERE job_id = %s", (job["id"],))


def test_runtime_trace_crosses_postgres_and_independent_otlp_worker(enterprise_runtime, monkeypatch):
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest, ExportTraceServiceResponse
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from agentbus.enterprise import app
    from test_control_plane import network_app

    collected = Queue()
    collector = FastAPI()

    @collector.post("/v1/traces")
    async def traces(request: Request):
        packet = ExportTraceServiceRequest.FromString(await request.body())
        collected.put(packet)
        return Response(ExportTraceServiceResponse().SerializeToString(), media_type="application/x-protobuf")

    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(app, "tracer", provider.get_tracer("acceptance"))
    shared_trace = "ab" * 16
    traceparent = f"00-{shared_trace}-{'cd' * 8}-01"
    client = enterprise_runtime.client
    tenant, owner = enterprise_runtime.create_tenant()
    job = submit(client, {**owner, "traceparent": traceparent}, "distributed-trace")
    api_span, = [
        span.context.span_id.to_bytes(8, "big")
        for span in exporter.get_finished_spans()
        if span.context.trace_id == int(shared_trace, 16)
    ]
    assert submit(client, owner, "distributed-trace")["id"] == job["id"]
    with network_app(collector) as origin:
        with worker_process(enterprise_runtime.dsn, tenant, trace_endpoint=origin + "/v1/traces"):
            assert wait_for_terminal(client, owner, job["id"])["status"] == "succeeded"
            try:
                packet = collected.get(timeout=12)
            except Empty:
                pytest.fail("Independent worker did not export the queued trace")
    provider.shutdown()
    resources, = packet.resource_spans
    assert any(key.key == "service.name" and key.value.string_value == "syndra-enterprise-worker"
               for key in resources.resource.attributes)
    received, = [span for scope in resources.scope_spans for span in scope.spans if span.name == "syndra.runtime.execute"]
    assert received.trace_id.hex() == shared_trace
    assert received.parent_span_id == api_span


def test_idle_claim_avoids_organization_lock_and_next_poll_sees_new_work(enterprise_runtime):
    client = enterprise_runtime.client
    tenant, owner = enterprise_runtime.create_tenant()
    foreign, outsider = enterprise_runtime.create_tenant()
    foreign_job = submit(client, outsider, "other-tenant-work")
    store = RuntimeStore(client.app.state.db)
    # This independent writer holds the organization row until claim returns.
    # An idle claim that still locks it will hit the actual database lock timeout.
    with store.db.transaction(tenant) as connection:
        assert connection.execute(
            "SELECT id FROM organizations WHERE id=%s FOR UPDATE", (tenant,),
        ).fetchone()
        assert store.claim(tenant, "empty", 10) is None
    job = submit(client, owner, "queued-after-idle")
    claimed = store.claim(tenant, "active", 10)
    assert claimed and claimed.job_id == job["id"]
    assert store.finish(claimed)
    assert store.claim(tenant, "empty-after-finish", 10) is None
    other = store.claim(foreign, "foreign-worker", 10)
    assert other and other.job_id == foreign_job["id"]


def test_positive_availability_is_never_authority(enterprise_runtime, monkeypatch):
    from agentbus.enterprise.runtime import store as runtime

    client = enterprise_runtime.client
    tenant, owner = enterprise_runtime.create_tenant()
    job = submit(client, owner, "cancel-after-hint")
    store = RuntimeStore(client.app.state.db)
    lock = runtime.lock_organization
    cancelled = []

    def cancel_before_lock(connection, tenant_id):
        # Cancel in another transaction between the read-only hint and lock.
        monkeypatch.setattr(runtime, "lock_organization", lock)
        result = client.post(f"/v1/runtime/jobs/{job['id']}/cancel", headers=owner)
        assert result.status_code == 200
        cancelled.append(result.json()["status"])
        return lock(connection, tenant_id)

    monkeypatch.setattr(runtime, "lock_organization", cancel_before_lock)
    assert store.claim(tenant, "claim-after-cancel", 10) is None
    assert cancelled == ["cancelled"]
    assert client.get(f"/v1/runtime/jobs/{job['id']}", headers=owner).json()["attempts"] == []
