"""Exercise SIEM delivery over TCP with PostgreSQL row isolation and real worker leases."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Queue

import pytest

from test_control_plane import add_member, client, httpx, network_app, success, tenants  # noqa: F401

from agentbus.enterprise.app import create_app
from agentbus.enterprise.audit import append_event
from agentbus.enterprise.siem_delivery import CONFIG_ENV, MAX_ATTEMPTS, SiemDelivery, load_siem_collectors

COLLECTOR = "/v1/security/siem/collectors"
DELIVERIES = COLLECTOR + "/central/deliveries"
TOKEN_ENV = "SYNDRA_SIEM_TOKEN_TEST"
TOKEN = "test-collector-token"


@contextmanager
def collector_server():
    requests = Queue()
    status = Queue()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            content = self.rfile.read(int(self.headers["Content-Length"]))
            requests.put((self.path, self.headers, json.loads(content)))
            code, headers = status.get_nowait() if not status.empty() else (202, {})
            self.send_response(code)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/ingest", requests, status
        finally:
            server.shutdown()
            thread.join(timeout=5)


def configure(path, monkeypatch, tenant_id, endpoint):
    path.write_text(json.dumps([{
        "tenant_id": tenant_id, "id": "central", "url": endpoint,
        "bearer_token_env": TOKEN_ENV, "allow_private": True,
    }]), encoding="utf-8")
    monkeypatch.setenv(CONFIG_ENV, str(path))
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    return load_siem_collectors(preview=True)


def append(database, tenant, *, fail=False):
    with database.transaction(tenant) as conn:
        event = append_event(conn, tenant, "owner", "security.alert.opened", "test-alert",
                             {"message": "private-audit-details"})
        if fail:
            raise RuntimeError("Rollback the source audit write")
        return event["sequence"]


def advance_due(database, tenant, sequence):
    with database.transaction(tenant) as conn:
        conn.execute(
            "UPDATE siem_deliveries SET due_at = clock_timestamp() - interval '1 second' WHERE sequence = %s",
            (sequence,),
        )


def test_siem_isolation_atomic_enqueue_retry_and_dead_letter(tenants, monkeypatch, tmp_path):
    (alpha, beta), settings = tenants
    tenant = alpha["tenant_id"]
    with collector_server() as (endpoint, received, statuses):
        config_path = tmp_path / "collectors.json"
        registry = configure(config_path, monkeypatch, tenant, endpoint)
        app = create_app(settings)
        delivery = SiemDelivery(app.state.db, registry)
        with (
            network_app(app) as url,
            client(url, alpha["credential"]["token"]) as owner,
            client(url, beta["credential"]["token"]) as outsider,
        ):
            assert httpx.get(url + COLLECTOR, trust_env=False).status_code == 401
            auditor_token = add_member(owner, "audit-reader", "auditor")
            with client(url, auditor_token) as auditor:
                assert success(auditor.get(COLLECTOR))["items"][0]["enabled"] is False
                assert auditor.put(COLLECTOR + "/central", json={"enabled": True}).status_code == 403
                assert success(owner.get(COLLECTOR))["items"][0]["configuration"] == "available"
                assert success(outsider.get(COLLECTOR))["items"] == []
                assert outsider.put(COLLECTOR + "/central", json={"enabled": True}).status_code == 404

            assert success(owner.put(COLLECTOR + "/central", json={"enabled": True}))["enabled"]
            assert delivery.deliver_once(tenant)
            first = received.get_nowait()
            assert first[2]["events"][0]["event"]["action"] == "security.siem_collector.updated"

            with pytest.raises(RuntimeError, match="Rollback"):
                append(app.state.db, tenant, fail=True)
            assert delivery.deliver_once(tenant) is False
            append(app.state.db, beta["tenant_id"])
            assert delivery.deliver_once(beta["tenant_id"]) is False
            assert outsider.get(DELIVERIES).status_code == 404

            sequence = append(app.state.db, tenant)
            statuses.put((429, {"Retry-After": "120"}))
            assert delivery.deliver_once(tenant)
            path, headers, body = received.get_nowait()
            assert path == "/ingest" and headers["Authorization"] == f"Bearer {TOKEN}"
            assert body["version"] == 1
            event = body["events"][0]
            assert event["event"]["kind"] == "alert"
            assert event["event"]["id"] == f"{tenant}:{sequence}"
            assert event["organization"] == {"id": tenant}
            assert "private-audit-details" not in json.dumps(body)
            assert TOKEN not in json.dumps(body)
            waiting = success(owner.get(DELIVERIES, params={"state": "pending"}))["items"][0]
            assert waiting["sequence"] == sequence and waiting["last_status"] == 429
            assert delivery.deliver_once(tenant) is False
            with app.state.db.transaction(tenant) as conn:
                backoff = conn.execute(
                    "SELECT due_at - last_attempt_at AS delay FROM siem_deliveries WHERE sequence = %s",
                    (sequence,),
                ).fetchone()["delay"]
                assert backoff.total_seconds() >= 120
            advance_due(app.state.db, tenant, sequence)
            statuses.put((204, {}))
            assert delivery.deliver_once(tenant)
            _, retried_headers, retried_body = received.get_nowait()
            assert retried_headers["Idempotency-Key"] == headers["Idempotency-Key"]
            assert retried_body == body
            with app.state.db.transaction(tenant) as conn:
                assert conn.execute(
                    "SELECT payload FROM siem_deliveries WHERE sequence = %s", (sequence,),
                ).fetchone()["payload"] is None

            sequence = append(app.state.db, tenant)
            statuses.put((302, {"Location": "/unexpected"}))
            assert delivery.deliver_once(tenant)
            _, rejected_headers, _ = received.get_nowait()
            assert received.empty()
            dead = success(owner.get(DELIVERIES, params={"state": "dead"}))["items"]
            assert [(item["sequence"], item["last_status"]) for item in dead] == [(sequence, 302)]
            retry_url = f"{DELIVERIES}/{sequence}/retry"
            with client(url, auditor_token) as auditor:
                assert auditor.post(retry_url).status_code == 403
            assert outsider.post(retry_url).status_code == 404
            assert success(owner.post(retry_url))["attempts"] == 0
            assert owner.post(retry_url).status_code == 409
            assert delivery.deliver_once(tenant)
            assert received.get_nowait()[1]["Idempotency-Key"] == rejected_headers["Idempotency-Key"]

            page = success(owner.get(DELIVERIES, params={"limit": 1}))
            older = success(owner.get(DELIVERIES, params={"before_sequence": page["next_before_sequence"]}))
            assert all(row["sequence"] < page["items"][0]["sequence"] for row in older["items"])

            changed = configure(config_path, monkeypatch, tenant, endpoint + "-changed")
            assert SiemDelivery(app.state.db, changed).deliver_once(tenant) is False
            assert success(owner.put(COLLECTOR + "/central", json={"enabled": False}))["enabled"] is False
            assert delivery.deliver_once(tenant) is False
            assert success(owner.put(COLLECTOR + "/central", json={"enabled": True}))["enabled"] is True
            assert delivery.deliver_once(tenant)


def test_siem_concurrent_claim_fencing_and_exhausted_recovery(tenants, monkeypatch, tmp_path):
    (alpha, _), settings = tenants
    tenant = alpha["tenant_id"]
    registry = configure(tmp_path / "collectors.json", monkeypatch, tenant, "http://127.0.0.1:19181/ingest")
    app = create_app(settings)
    delivery = SiemDelivery(app.state.db, registry)
    with network_app(app) as url, client(url, alpha["credential"]["token"]) as owner:
        success(owner.put(COLLECTOR + "/central", json={"enabled": True}))
        with ThreadPoolExecutor(max_workers=2) as workers:
            claims = [item for item in workers.map(delivery.claim, (tenant, tenant)) if item]
        assert len(claims) == 1
        first = claims[0]
        for attempt in range(2, MAX_ATTEMPTS + 1):
            with app.state.db.transaction(tenant) as conn:
                conn.execute(
                    "UPDATE siem_deliveries SET lease_until = clock_timestamp() - interval '1 second' "
                    "WHERE sequence = %s",
                    (first["sequence"],),
                )
            replacement = delivery.claim(tenant)
            assert replacement["attempts"] == attempt
            assert replacement["lease_token"] != first["lease_token"]
            assert delivery.finish(first, "delivered", 200) is False
            first = replacement
        with app.state.db.transaction(tenant) as conn:
            conn.execute("UPDATE siem_deliveries SET lease_until = clock_timestamp() - interval '1 second'")
        assert delivery.claim(tenant) is None
        [dead] = success(owner.get(DELIVERIES, params={"state": "dead"}))["items"]
        assert dead["attempts"] == MAX_ATTEMPTS and dead["last_error"] == "lease_expired"


def test_standalone_worker_drains_to_a_real_collector(tenants, monkeypatch, tmp_path):
    (alpha, _), settings = tenants
    tenant = alpha["tenant_id"]
    with collector_server() as (endpoint, received, _):
        configure(tmp_path / "collectors.json", monkeypatch, tenant, endpoint)
        with network_app(settings) as url, client(url, alpha["credential"]["token"]) as owner:
            success(owner.put(COLLECTOR + "/central", json={"enabled": True}))
            env = {
                **os.environ, "SYNDRA_ENTERPRISE_DSN": settings.dsn,
                "SYNDRA_ENTERPRISE_PREVIEW": "1", "SYNDRA_ENTERPRISE_SIEM_TENANTS": tenant,
            }
            with subprocess.Popen([sys.executable, "-m", "agentbus.enterprise.siem_worker"], env=env) as worker:
                try:
                    deadline = time.monotonic() + 12
                    while time.monotonic() < deadline:
                        rows = success(owner.get(DELIVERIES, params={"state": "delivered"}))["items"]
                        if rows or worker.poll() is not None:
                            break
                        time.sleep(0.15)
                    assert len(rows) == 1
                    assert received.get_nowait()[2]["events"][0]["event"]["sequence"] == rows[0]["sequence"]
                finally:
                    worker.terminate()
                    worker.wait(timeout=10)


@pytest.mark.parametrize("url", [
    "http://192.168.0.1/ingest",
    "https://169.254.169.254/ingest",
    "https://collector.example.test/ingest",
    "https://[::ffff:127.0.0.1]/ingest",
    "https://user@127.0.0.1/ingest",
    "https://127.0.0.1/ingest?token=secret",
])
def test_collector_config_rejects_unapproved_network_shapes(monkeypatch, tmp_path, url):
    with pytest.raises(ValueError):
        configure(tmp_path / "collectors.json", monkeypatch, "test-tenant", url)
