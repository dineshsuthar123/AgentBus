import os

from test_control_plane import action, add_agent, client, network_app, psycopg, success, tenants  # noqa: F401

from agentbus.enterprise.runtime.models import digest


def test_operational_summary_preserves_tenant_and_time_boundaries(tenants):
    (alpha, beta), settings = tenants
    with (
        network_app(settings) as base_url,
        client(base_url, alpha["credential"]["token"]) as first,
        client(base_url, beta["credential"]["token"]) as second,
    ):
        empty = {"window_hours": 24, "agents": {"total": 0, "enabled": 0},
                 "actions": [], "workflows": [], "open_alerts": 0}
        assert success(second.get("/v1/observability/summary")) == empty
        agent, credential = add_agent(first, "postgres.counter.set")
        with client(base_url, credential["token"]) as workload:
            def submit(key):
                return success(workload.post("/v1/actions/submit", json=action(
                    agent, "postgres.counter.set", key, arguments={"expected_revision": 0, "value": 1},
                )))

            historical = submit("summary-historical")
            recent = submit("summary-recent")
        assert historical["state"] == recent["state"] == "DENIED"
        with psycopg.connect(os.environ["SYNDRA_ENTERPRISE_TEST_ADMIN_DSN"]) as admin:
            admin.execute(
                "UPDATE syndra_enterprise.actions SET created_at = statement_timestamp() - interval '25 hours' "
                "WHERE tenant_id = %s AND id = %s",
                (alpha["tenant_id"], historical["id"]),
            )
        document = {"test": "rollup"}
        success(first.post("/v1/runtime/jobs", json={
            "idempotency_key": "summary-job", "kind": "digest.verify.v1",
            "payload": {"document": document, "expected_sha256": digest(document)},
        }), 202)

        assert success(first.get("/v1/observability/summary")) == {
            **empty, "agents": {"total": 1, "enabled": 1},
            "actions": [{"decision": "DENY", "state": "DENIED", "verification_state": None, "count": 1}],
            "workflows": [{"status": "queued", "count": 1}],
        }
        assert success(second.get("/v1/observability/summary")) == empty
