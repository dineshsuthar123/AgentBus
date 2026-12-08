"""Exercise concurrent alert escalation and investigation provenance over real TCP and PostgreSQL."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Barrier
from uuid import uuid4

from test_control_plane import action, add_agent, add_member, client, network_app, success, tenants  # noqa: F401
from test_siem_delivery import collector_server, configure

from agentbus.enterprise import operations
from agentbus.enterprise.app import create_app
from agentbus.enterprise.audit import append_event
from agentbus.enterprise.siem_delivery import SiemDelivery


def alert_for_repeated_denials(owner, url):
    operation = "external.denied"
    agent_id, credential = add_agent(owner, operation)
    with client(url, credential["token"]) as workload:
        for attempt in range(3):
            record = success(workload.post("/v1/actions/submit", json=action(agent_id, operation, f"denial-{attempt}")))
            assert record["state"] == "DENIED"
    [alert] = success(owner.get("/v1/security/alerts"))["items"]
    assert alert["action_id"] == record["id"]
    return alert


def test_escalation_winner_is_shared_across_replicas_and_sent_to_siem(tenants, monkeypatch, tmp_path):
    (alpha, beta), settings = tenants
    tenant_id = alpha["tenant_id"]
    trace_id = "12" * 16
    trace_header = {"traceparent": f"00-{trace_id}-{'34' * 8}-01"}
    with collector_server() as (destination, received, _):
        collectors = configure(tmp_path / "collectors.json", monkeypatch, tenant_id, destination)
        app = create_app(settings)
        with (
            network_app(app) as primary,
            network_app(settings) as replica,
            client(primary, alpha["credential"]["token"]) as owner,
            client(replica, beta["credential"]["token"]) as outsider,
        ):
            responder = add_member(owner, "responder", "security_admin")
            scoped_token = add_member(owner, "scoped", "operator")
            auditor_token = add_member(owner, "auditor", "auditor")
            add_member(owner, "disabled", "operator")
            success(owner.put("/v1/members/scoped/resource-scope", json={"project": "default"}))
            success(owner.delete("/v1/members/disabled"), 204)
            alert = alert_for_repeated_denials(owner, primary)
            path = f"/v1/security/alerts/{alert['id']}"
            assert owner.get(path + "/escalation").status_code == 404
            with client(primary, scoped_token) as scoped, client(primary, auditor_token) as auditor:
                assert scoped.post(path + "/escalate").status_code == 403
                assert auditor.post(path + "/escalate").status_code == 403
            assert outsider.post(path + "/escalate").status_code == 404
            for unavailable in ("scoped", "disabled", "auditor", "missing"):
                assert owner.post(path + "/escalate", json={"assignee_id": unavailable}).status_code == 422
            assert success(owner.get("/v1/security/incidents"))["items"] == []
            success(owner.put("/v1/security/siem/collectors/central", json={"enabled": True}))

            barrier = Barrier(6)

            def try_escalation(attempt):
                url = primary if attempt % 2 else replica
                with client(url, responder) as responder_client:
                    barrier.wait(timeout=5)
                    return responder_client.post(path + "/escalate", json={
                        "title": f"Escalation contender {attempt}", "assignee_id": "responder",
                    }, headers=trace_header)

            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(try_escalation, range(6)))
            assert sorted(response.status_code for response in results) == [200] * 5 + [201]
            winning = next(response.json() for response in results if response.status_code == 201)
            assert all(response.json() == winning for response in results)
            incident = winning["incident"]
            escalation = winning["escalation"]
            assert {"alert_id": alert["id"], "incident_id": incident["id"],
                    "escalated_by": "responder", "trace_id": trace_id}.items() <= escalation.items()
            assert incident["assignee_id"] == "responder" and incident["state"] == "OPEN"
            [listed] = success(owner.get("/v1/security/incidents"))["items"]
            assert listed["id"] == incident["id"]

            incident_url = f"/v1/security/incidents/{incident['id']}"
            with client(replica, auditor_token) as auditor:
                assert success(auditor.get(path + "/escalation")) == winning
                case = success(auditor.get(incident_url, headers=trace_header))
            assert outsider.get(path + "/escalation").status_code == 404
            assert outsider.get(incident_url).status_code == 404
            assert case["escalation"]["audit_digest"] == escalation["audit_digest"]
            assert datetime.fromisoformat(case["escalation"]["escalated_at"]) == datetime.fromisoformat(escalation["escalated_at"])
            assert [item["id"] for item in case["alerts"]] == [alert["id"]]
            [provenance] = case["action_provenance"]
            assert provenance["action_id"] == alert["action_id"]
            assert provenance["state"] == "DENIED" and provenance["trace_id"] is None
            assert "arguments" not in provenance and "reported_result" not in provenance
            [record] = [item for item in case["timeline"] if item["kind"] == "security.alert.escalated"]
            assert record["details"]["alert_id"] == alert["id"]
            assert record["digest"] == escalation["audit_digest"]
            assert record["sequence"] == escalation["audit_sequence"]
            assert record["previous_digest"]
            worker = SiemDelivery(app.state.db, collectors)
            assert worker.deliver_once(tenant_id)
            assert worker.deliver_once(tenant_id)
            assert worker.deliver_once(tenant_id) is False
            events = [received.get_nowait()[2]["events"][0] for _ in range(2)]
            [event] = [item for item in events if item["event"]["action"] == "security.alert.escalated"]
            assert event["syndra"]["target_id"] == incident["id"]
            assert event["event"]["hash"] == escalation["audit_digest"]
            assert event["event"]["sequence"] == escalation["audit_sequence"]
            assert received.empty()
            assert success(owner.get("/v1/audit/export"))["integrity_valid"]


def test_investigation_distinguishes_dispatch_trace_and_revalidates_assignment(tenants):
    (alpha, _), settings = tenants
    app = create_app(settings)
    tenant_id = alpha["tenant_id"]
    operation = "external.inspect"
    dispatch_trace_id = "57" * 16
    with network_app(app) as url, client(url, alpha["credential"]["token"]) as owner:
        add_member(owner, "incident-responder", "operator")
        agent_id, credential = add_agent(owner, operation)
        success(owner.post("/v1/policies", json={"rules": [
            {"name": "Allow test inspection", "operation": operation, "effect": "ALLOW"},
        ]}), 201)
        with client(url, credential["token"]) as workload:
            submitted = success(workload.post("/v1/actions/submit", json=action(
                agent_id, operation, "dispatch-provenance", arguments={"private": True},
            )))
            success(workload.post(f"/v1/actions/{submitted['id']}/dispatch", headers={
                "traceparent": f"00-{dispatch_trace_id}-{'19' * 8}-01",
            }))
        alert_id = uuid4().hex
        with app.state.db.transaction(tenant_id) as conn:
            conn.execute(
                """
                INSERT INTO security_alerts (tenant_id,id,agent_id,action_id,severity,rule)
                VALUES (%s,%s,%s,%s,'MEDIUM','test_dispatch_alert')
                """,
                (tenant_id, alert_id, agent_id, submitted["id"]),
            )
            append_event(conn, tenant_id, "owner", "security.alert.opened", alert_id, {"operation": operation})

        first = success(owner.post("/v1/security/incidents", json={
            "title": "Manual case", "assignee_id": "incident-responder", "alerts": [alert_id],
        }), 201)
        second = success(owner.post(f"/v1/security/alerts/{alert_id}/escalate"), 201)["incident"]
        assert first["id"] != second["id"]
        assert second["title"] == "Investigate test dispatch alert"
        case_url = f"/v1/security/incidents/{first['id']}"
        case = success(owner.get(case_url))
        assert case["escalation"] is None
        [record] = case["action_provenance"]
        assert record["trace_id"] == dispatch_trace_id
        assert record["action_id"] == submitted["id"] and record["fingerprint"] == submitted["fingerprint"]
        assert record["state"] == "DISPATCHED" and "arguments" not in record

        success(owner.put("/v1/members/incident-responder/resource-scope", json={"project": "default"}))
        change = {"state": "INVESTIGATING", "assignee_id": "incident-responder"}
        assert owner.patch(case_url, json=change).status_code == 422
        assert success(owner.patch(case_url, json={"state": "INVESTIGATING", "assignee_id": None}))["assignee_id"] is None


def test_failed_escalation_rolls_back_incident_audit_and_outbox(tenants, monkeypatch, tmp_path):
    (alpha, _), settings = tenants
    tenant_id = alpha["tenant_id"]
    configure(tmp_path / "collectors.json", monkeypatch, tenant_id, "http://127.0.0.1:19217/ingest")
    app = create_app(settings)
    original = operations.append_event

    def append_then_fail(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("Injected failure after audit and outbox insertion")

    with network_app(app) as url, client(url, alpha["credential"]["token"]) as owner:
        alert = alert_for_repeated_denials(owner, url)
        success(owner.put("/v1/security/siem/collectors/central", json={"enabled": True}))
        path = f"/v1/security/alerts/{alert['id']}"
        with monkeypatch.context() as injected_failure:
            injected_failure.setattr(operations, "append_event", append_then_fail)
            assert owner.post(path + "/escalate", headers={"Connection": "close"}).status_code == 500
        assert owner.get(path + "/escalation").status_code == 404
        assert success(owner.get("/v1/security/incidents"))["items"] == []
        with app.state.db.transaction(tenant_id) as conn:
            assert conn.execute("SELECT count(*) AS count FROM alert_escalations").fetchone()["count"] == 0
            assert conn.execute("SELECT count(*) AS count FROM siem_deliveries").fetchone()["count"] == 1
            assert conn.execute(
                "SELECT count(*) AS count FROM audit_events WHERE kind = 'security.alert.escalated'",
            ).fetchone()["count"] == 0
        assert success(owner.post(path + "/escalate"), 201)["escalation"]["alert_id"] == alert["id"]
