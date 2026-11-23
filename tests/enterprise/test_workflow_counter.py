"""Governed counter workflows against disposable PostgreSQL and native worker processes."""

import os
import subprocess
import sys
import time
from uuid import uuid4

from agentbus.enterprise.actions import ActionService
from agentbus.enterprise.runtime.models import digest
from agentbus.enterprise.runtime.store import RuntimeStore
from agentbus.enterprise.runtime.worker import work_once
from agentbus.enterprise.sdk import receipt_integrity

from test_runtime import enterprise_runtime, worker_process
from test_workflows import approval, definition, member, run_status, wait_for_run


def successful(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def workload(client, owner):
    agent = successful(client.post("/v1/agents", headers=owner, json={
        "name": "Workflow workload", "capabilities": ["postgres.counter.set"],
    }), 201)
    credential = successful(client.post(f"/v1/agents/{agent['id']}/credentials", headers=owner, json={
        "ttl_seconds": 600,
    }), 201)
    return agent["id"], credential["id"], {"Authorization": "Bearer " + credential["token"]}


def counter_action(client, owner, actor, agent_id, counter):
    successful(client.post("/v1/policies", headers=owner, json={"rules": [{
        "name": "Counter review", "effect": "REQUIRE_APPROVAL", "operation": "postgres.counter.set",
        "approval_stages": [{"role": "owner"}],
    }]}), 201)
    created = successful(client.post("/v1/actions/submit", headers=actor, json={
        "agent_id": agent_id, "operation": "postgres.counter.set", "resource": f"counter:{counter}",
        "arguments": {"expected_revision": 0, "value": 43}, "idempotency_key": uuid4().hex,
    }))
    assert created["state"] == "PENDING_APPROVAL"
    return created


def launch(client, actor, action, key="counter-workflow"):
    return client.post("/v1/runtime/workflow-runs", headers=actor, json={
        "definition_id": "supply", "revision": 1, "idempotency_key": key, "attempt_budget": 4,
        "action_bindings": {"apply": {"action_id": action["id"], "fingerprint": action["fingerprint"]}},
    })


def publish(client, owner, *, additional_vote=None, dependent=False):
    steps = [{"id": "apply", "kind": "action.counter.execute.v1", "approval_role": additional_vote,
              "max_attempts": 2}]
    if dependent:
        document = {"stage": "after-counter"}
        steps.append({
            "id": "verified", "kind": "digest.verify.v1", "depends_on": ["apply"], "max_attempts": 2,
            "payload": {"document": document, "expected_sha256": digest(document)},
        })
    successful(definition(client, owner, steps), 201)


def approve_action(client, owner, action):
    result = successful(client.post(f"/v1/actions/{action['id']}/approvals", headers=owner,
                                    json={"decision": "approve"}))
    assert result["state"] == "READY"
    return result


def test_governed_counter_workflow_recovers_committed_effect_after_process_death(enterprise_runtime):
    client = enterprise_runtime.client
    tenant, owner = enterprise_runtime.create_tenant()
    reviewer = member(client, owner, "workflow-approver", "approver")
    agent, _, actor = workload(client, owner)
    _, outsider = enterprise_runtime.create_tenant()
    _, _, foreign_actor = workload(client, outsider)
    counter = uuid4().hex
    action = counter_action(client, owner, actor, agent, counter)
    publish(client, owner, additional_vote="approver", dependent=True)
    publish(client, outsider)
    assert launch(client, actor, action).status_code == 409
    action = approve_action(client, owner, action)
    assert launch(client, owner, action).status_code == 403
    assert launch(client, foreign_actor, action).status_code == 404
    assert launch(client, actor, {**action, "fingerprint": "0" * 64}).status_code == 409

    run = successful(launch(client, actor, action), 202)
    run_id = run["id"]
    step = run["steps"][0]
    assert step["action_binding"] == {"action_id": action["id"], "fingerprint": action["fingerprint"]}
    assert successful(launch(client, actor, action), 202)["id"] == run_id
    assert launch(client, actor, {**action, "fingerprint": "0" * 64}).status_code == 409
    assert launch(client, actor, action, key="duplicate-workflow").status_code == 409
    assert client.post(f"/v1/actions/{action['id']}/execute", headers=actor).status_code == 409
    assert client.get(f"/v1/counters/{counter}", headers=owner).status_code == 404
    store = RuntimeStore(client.app.state.db)
    assert store.claim(tenant, "still-waiting", 10) is None
    successful(approval(client, reviewer, run_id, "apply", step["approval_fingerprint"]))

    program = """
import os
from agentbus.enterprise.actions import ActionService
from agentbus.enterprise.db import Database
from agentbus.enterprise.runtime.store import RuntimeStore
db = Database(os.environ['SYNDRA_ENTERPRISE_DSN'])
db.open()
store = RuntimeStore(db)
claim = store.claim(os.environ['SYNDRA_ENTERPRISE_WORKER_TENANTS'], 'crash-after-counter', 1)
assert claim is not None and store.apply_counter_job(claim, ActionService(db))
os._exit(7)
"""
    process = subprocess.run([sys.executable, "-c", program], timeout=12, env={
        **os.environ, "SYNDRA_ENTERPRISE_DSN": enterprise_runtime.dsn, "SYNDRA_ENTERPRISE_WORKER_TENANTS": tenant,
    })
    assert process.returncode == 7
    assert successful(client.get(f"/v1/actions/{action['id']}", headers=actor))["state"] == "DISPATCHED"
    assert successful(client.get(f"/v1/counters/{counter}", headers=owner))["revision"] == 1

    with worker_process(enterprise_runtime.dsn, tenant), worker_process(enterprise_runtime.dsn, tenant):
        settled = wait_for_run(client, owner, run_id, lambda report: report["status"] == "succeeded")
    effect, dependent = settled["steps"]
    assert effect["result"]["verification_state"] == "VERIFIED_SUCCESS"
    assert effect["result"]["action_id"] == action["id"]
    assert effect["fence"] == effect["attempt"] == 1
    assert dependent["result"]["match"] is True
    attempts = successful(client.get(f"/v1/runtime/jobs/{effect['id']}", headers=actor))["attempts"]
    assert [item["status"] for item in attempts] == ["succeeded"] and attempts[0]["effect_started"]
    assert successful(client.get(f"/v1/counters/{counter}", headers=owner))["revision"] == 1
    assert receipt_integrity(successful(client.get(f"/v1/actions/{action['id']}/receipt", headers=actor)))


def test_workflow_rechecks_the_bound_credential_and_vote_after_claim(enterprise_runtime):
    client = enterprise_runtime.client
    tenant, owner = enterprise_runtime.create_tenant()
    agent, credential, actor = workload(client, owner)
    reviewer = member(client, owner, "reviewer-before-effect", "approver")
    publish(client, owner, additional_vote="approver")
    counter = uuid4().hex
    action = approve_action(client, owner, counter_action(client, owner, actor, agent, counter))
    run = successful(launch(client, actor, action), 202)
    successful(approval(client, reviewer, run["id"], "apply", run["steps"][0]["approval_fingerprint"]))
    store = RuntimeStore(client.app.state.db)
    claim = store.claim(tenant, "claimed-before-revocation", 15)
    assert claim is not None
    replacement = successful(client.post(f"/v1/agents/{agent}/credentials", headers=owner,
                                         json={"ttl_seconds": 600}), 201)
    assert client.delete(f"/v1/agents/{agent}/credentials/{credential}", headers=owner).status_code == 204
    assert store.apply_counter_job(claim, ActionService(store.db)) is None
    blocked = run_status(client, owner, run["id"])
    assert blocked["status"] == "failed"
    assert blocked["steps"][0]["error_code"] == "WORKFLOW_ACTION_CREDENTIAL_REVOKED"
    assert client.get(f"/v1/counters/{counter}", headers=owner).status_code == 404
    assert not successful(client.get(f"/v1/runtime/jobs/{claim.job_id}", headers=owner))["effect_started"]

    fresh = {"Authorization": "Bearer " + replacement["token"]}
    counter = uuid4().hex
    action = approve_action(client, owner, counter_action(client, owner, fresh, agent, counter))
    vote_check = successful(launch(client, fresh, action, key="recheck-approval-run"), 202)
    successful(approval(client, reviewer, vote_check["id"], "apply", vote_check["steps"][0]["approval_fingerprint"]))
    claim = store.claim(tenant, "claimed-before-vote-change", 15)
    assert claim is not None
    successful(client.put("/v1/members/reviewer-before-effect/resource-scope", headers=owner,
                          json={"project": "default"}))
    assert store.apply_counter_job(claim, ActionService(store.db)) is None
    changed = run_status(client, owner, vote_check["id"])
    assert changed["steps"][0]["error_code"] == "WORKFLOW_APPROVAL_CHANGED"
    assert client.get(f"/v1/counters/{counter}", headers=owner).status_code == 404


def test_counter_conflict_is_verified_without_reapplying(enterprise_runtime):
    client = enterprise_runtime.client
    tenant, owner = enterprise_runtime.create_tenant()
    agent, _, actor = workload(client, owner)
    counter = uuid4().hex
    initial = approve_action(client, owner, counter_action(client, owner, actor, agent, counter))
    successful(client.post(f"/v1/actions/{initial['id']}/execute", headers=actor))
    later = approve_action(client, owner, counter_action(client, owner, actor, agent, counter))
    publish(client, owner)
    run = successful(launch(client, actor, later), 202)
    assert work_once(RuntimeStore(client.app.state.db), tenant, "workflow-observer", 15)
    failed = run_status(client, owner, run["id"])
    assert failed["status"] == "failed"
    assert failed["steps"][0]["error_code"] == "WORKFLOW_ACTION_CONFLICT"
    assert failed["steps"][0]["result"]["verification_state"] == "CONFLICT"
    assert successful(client.get(f"/v1/counters/{counter}", headers=owner))["revision"] == 1


def test_expired_counter_claim_cannot_apply_or_settle(enterprise_runtime):
    client = enterprise_runtime.client
    tenant, owner = enterprise_runtime.create_tenant()
    agent, _, actor = workload(client, owner)
    counter = uuid4().hex
    action = approve_action(client, owner, counter_action(client, owner, actor, agent, counter))
    publish(client, owner)
    run = successful(launch(client, actor, action), 202)
    store = RuntimeStore(client.app.state.db)
    stale = store.claim(tenant, "expired-worker", 1)
    assert stale is not None
    time.sleep(1.05)
    assert store.apply_counter_job(stale, ActionService(store.db)) is None
    assert client.get(f"/v1/counters/{counter}", headers=owner).status_code == 404
    assert run_status(client, owner, run["id"])["steps"][0]["status"] == "running"
    with worker_process(enterprise_runtime.dsn, tenant):
        result = wait_for_run(client, owner, run["id"], lambda report: report["status"] == "succeeded")
    assert result["steps"][0]["fence"] == 2
    attempts = successful(client.get(f"/v1/runtime/jobs/{stale.job_id}", headers=owner))["attempts"]
    assert [item["status"] for item in attempts] == ["retry", "succeeded"]
    assert [item["effect_started"] for item in attempts] == [False, True]
