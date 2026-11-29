from contextlib import closing

import pytest

from test_control_plane import client, network_app, psycopg, success, tenants  # noqa: F401

from agentbus.enterprise.db import Database
from agentbus.enterprise.runtime.models import digest


def test_queue_notifications_are_delivered_only_after_commit_and_have_no_payload(tenants):
    (alpha, _), settings = tenants
    tenant = alpha["tenant_id"]
    with (
        network_app(settings) as base_url,
        client(base_url, alpha["credential"]["token"]) as owner,
        psycopg.connect(settings.dsn, autocommit=True) as listener,
    ):
        listener.execute("LISTEN syndra_runtime_changed")
        document = {"message": "fixture"}
        job = success(owner.post("/v1/runtime/jobs", json={
            "idempotency_key": "notification-test", "kind": "digest.verify.v1",
            "payload": {"document": document, "expected_sha256": digest(document)},
        }), 202)
        with closing(listener.notifies(timeout=2, stop_after=1)) as notifications:
            received, = notifications
        assert received.channel == "syndra_runtime_changed" and received.payload == ""

        db = Database(settings.dsn)
        db.open()
        try:
            with pytest.raises(RuntimeError, match="rollback"):
                with db.transaction(tenant) as conn:
                    conn.execute("UPDATE runtime_jobs SET status = 'cancelled' WHERE id = %s", (job["id"],))
                    raise RuntimeError("rollback test update")
            with closing(listener.notifies(timeout=0.25, stop_after=1)) as notifications:
                assert list(notifications) == []
        finally:
            db.close()
        assert success(owner.get(f"/v1/runtime/jobs/{job['id']}"))["status"] == "queued"
