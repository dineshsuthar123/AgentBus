"""Workflow API and distributed scheduling against disposable PostgreSQL."""

import time

from agentbus.enterprise.runtime.models import digest
from agentbus.enterprise.runtime.store import RuntimeStore
from test_runtime import enterprise_runtime, worker_process


RUNTIME = "/v1/runtime"


def step(name, *, document=None, **fields):
    if document is None:
        document = {"step": name}
    return {
        "id": name,
        "kind": "digest.verify.v1",
        "payload": {"document": document, "expected_sha256": digest(document)},
        "max_attempts": 2,
        **fields,
    }


def definition(client, owner, steps, revision=0):
    return client.put(
        f"{RUNTIME}/workflow-definitions/supply", headers=owner,
        json={"name": "Supply check", "steps": steps, "expected_revision": revision},
    )


def launch(client, owner, *, key="workflow-key", revision=1, attempts=8, deadline=3600):
    return client.post(
        f"{RUNTIME}/workflow-runs", headers=owner,
        json={"definition_id": "supply", "revision": revision, "idempotency_key": key,
              "attempt_budget": attempts, "deadline_seconds": deadline},
    )


def approval(client, principal, run_id, step_id, fingerprint, decision="approve"):
    return client.post(
        f"{RUNTIME}/workflow-runs/{run_id}/steps/{step_id}/approval", headers=principal,
        json={"fingerprint": fingerprint, "decision": decision},
    )


def member(client, owner, member_id, role):
    response = client.post("/v1/members", headers=owner, json={"id": member_id, "role": role})
    assert response.status_code == 201, response.text
    response = client.post(f"/v1/members/{member_id}/preview-credentials", headers=owner,
                           json={"ttl_seconds": 600})
    assert response.status_code == 201, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def run_status(client, owner, run_id):
    response = client.get(f"{RUNTIME}/workflow-runs/{run_id}", headers=owner)
    assert response.status_code == 200, response.text
    return response.json()


def wait_for_run(client, owner, run_id, ready, timeout=16):
    deadline = time.monotonic() + timeout
    while True:
        row = run_status(client, owner, run_id)
        if ready(row):
            return row
        assert time.monotonic() < deadline, row
        time.sleep(0.15)


def test_two_worker_pools_recover_interrupted_dag_and_pin_revision(enterprise_runtime):
    client = enterprise_runtime.client
    dsn = enterprise_runtime.dsn
    tenant, owner = enterprise_runtime.create_tenant()
    _, foreign = enterprise_runtime.create_tenant()
    approver = member(client, owner, "reviewer", "approver")
    validate = step("validate", pool="ingestion")
    sha = validate["payload"]["expected_sha256"]
    dependency = {
        "id": "aggregate", "kind": "digest.verify_dependencies.v1", "depends_on": ["validate"],
        "pool": "verification", "approval_role": "approver", "max_attempts": 2,
        "payload": {"expected_sha256": digest({
            "validate": {"observed_sha256": sha, "expected_sha256": sha, "match": True},
        })},
    }
    response = definition(client, owner, [validate, dependency])
    assert response.status_code == 201, response.text
    assert definition(client, owner, [step("replacement")], revision=1).status_code == 201
    assert definition(client, owner, [validate]).status_code == 409

    response = launch(client, owner)
    assert response.status_code == 202, response.text
    run = response.json()
    run_id = run["id"]
    assert run["revision"] == 1
    assert launch(client, owner).json()["id"] == run_id
    assert launch(client, owner, revision=2).status_code == 409
    assert client.get(f"{RUNTIME}/workflow-runs/{run_id}", headers=foreign).status_code == 404
    assert client.get(f"{RUNTIME}/workflow-definitions/supply/1", headers=foreign).status_code == 404
    assert approval(client, approver, run_id, "aggregate", "0" * 64).status_code == 409

    with worker_process(dsn, tenant, pool="ingestion", mode="claim_then_interrupt") as crash:
        assert crash.wait(timeout=10) == 7
    with worker_process(dsn, tenant, pool="ingestion"), worker_process(dsn, tenant, pool="verification"):
        waiting = wait_for_run(client, owner, run_id, lambda row: row["steps"][0]["approval_fingerprint"])
        aggregate, root = waiting["steps"]
        assert root["status"] == "succeeded" and root["fence"] == 2
        assert aggregate["status"] == "queued"
        fingerprint = aggregate["approval_fingerprint"]
        assert approval(client, owner, run_id, "aggregate", fingerprint).status_code == 403
        assert approval(client, approver, run_id, "aggregate", "0" * 64).status_code == 409
        pools = client.get(f"{RUNTIME}/workers", headers=owner).json()["items"]
        assert {row["pool"] for row in pools} == {"ingestion", "verification"}
        paused = client.post(f"{RUNTIME}/workflow-runs/{run_id}/control/pause", headers=owner)
        assert paused.json()["paused"] is True
        assert approval(client, approver, run_id, "aggregate", fingerprint).status_code == 200

    with worker_process(dsn, tenant, pool="verification"):
        resumed = client.post(f"{RUNTIME}/workflow-runs/{run_id}/control/resume", headers=owner)
        assert resumed.json()["paused"] is False
        result = wait_for_run(client, owner, run_id, lambda row: row["status"] == "succeeded")
    assert result["steps"][0]["result"]["match"]
    root_attempts = client.get(f"{RUNTIME}/jobs/{root['id']}", headers=owner).json()["attempts"]
    aggregate_attempts = client.get(f"{RUNTIME}/jobs/{aggregate['id']}", headers=owner).json()["attempts"]
    assert [attempt["status"] for attempt in root_attempts] == ["retry", "succeeded"]
    assert root_attempts[1]["worker_id"] != aggregate_attempts[0]["worker_id"]
    assert approval(client, approver, run_id, "aggregate", fingerprint).status_code == 200
    assert approval(client, approver, run_id, "aggregate", fingerprint, "reject").status_code == 409


def test_workflow_admission_failure_and_propagated_cancellation(enterprise_runtime):
    client = enterprise_runtime.client
    tenant, owner = enterprise_runtime.create_tenant()
    invalid = definition(client, owner, [step("a", depends_on=["b"]), step("b", depends_on=["a"])])
    assert invalid.status_code == 422
    assert definition(client, owner, [step("a", depends_on=["missing"])]).status_code == 422
    fail = step("a")
    fail["payload"]["expected_sha256"] = "0" * 64
    assert definition(client, owner, [fail, step("b", depends_on=["a"])]).status_code == 201
    assert launch(client, owner, attempts=3).status_code == 422
    settings = {"paused": False, "max_queued": 2, "max_running": 1}
    assert client.put(f"{RUNTIME}/settings", headers=owner, json=settings).status_code == 200
    response = launch(client, owner)
    assert response.status_code == 202, response.text
    run = response.json()
    assert launch(client, owner, key="overflow-key").status_code == 429
    assert client.post(f"{RUNTIME}/jobs/{run['steps'][0]['id']}/cancel", headers=owner).status_code == 409
    with worker_process(enterprise_runtime.dsn, tenant):
        result = wait_for_run(client, owner, run["id"], lambda row: row["status"] == "failed")
    assert [step["status"] for step in result["steps"]] == ["failed", "cancelled"]
    assert result["steps"][1]["attempt"] == 0
    second = launch(client, owner, key="cancel-key").json()
    cancelled = client.post(f"{RUNTIME}/workflow-runs/{second['id']}/control/cancel", headers=owner)
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
    assert [step["status"] for step in cancelled.json()["steps"]] == ["cancelled", "cancelled"]


def test_workflow_claim_rechecks_live_approval_and_isolates_fingerprints(enterprise_runtime):
    client = enterprise_runtime.client
    tenant, owner = enterprise_runtime.create_tenant()
    approver = member(client, owner, "first-approver", "approver")
    other = member(client, owner, "second-approver", "approver")
    assert definition(client, owner, [step("gate", approval_role="approver")]).status_code == 201
    first = launch(client, owner).json()
    second = launch(client, owner, key="second-workflow").json()
    first_fp = first["steps"][0]["approval_fingerprint"]
    second_fp = second["steps"][0]["approval_fingerprint"]
    assert first_fp != second_fp
    assert approval(client, approver, second["id"], "gate", first_fp).status_code == 409
    assert approval(client, approver, first["id"], "gate", first_fp).status_code == 200
    scope = client.put("/v1/members/first-approver/resource-scope", headers=owner, json={"project": "other"})
    assert scope.status_code == 200, scope.text
    store = RuntimeStore(client.app.state.db)
    assert store.claim(tenant, "workflow-test-worker", 10) is None
    assert approval(client, other, second["id"], "gate", second_fp, "reject").json()["status"] == "cancelled"
    assert approval(client, other, first["id"], "gate", first_fp).status_code == 200
    claim = store.claim(tenant, "workflow-test-worker", 10)
    assert claim is not None and claim.workflow_run_id == first["id"]
    assert store.finish(claim, result={"match": True})


def test_workflows_stop_after_deadline_and_live_authority_changes(enterprise_runtime):
    client = enterprise_runtime.client
    tenant, owner = enterprise_runtime.create_tenant()
    requester = member(client, owner, "requester", "developer")
    assert definition(client, owner, [step("gate", approval_role="approver")]).status_code == 201
    expiring = launch(client, owner, deadline=1).json()
    assert launch(client, owner, deadline=2).status_code == 409
    assert client.post(f"{RUNTIME}/workflow-runs/{expiring['id']}/control/pause", headers=owner).status_code == 200
    revoked = launch(client, requester, key="revoked-workflow").json()
    assert client.put("/v1/members/requester/resource-scope", headers=owner, json={
        "project": "unrelated",
    }).status_code == 200
    store = RuntimeStore(client.app.state.db)
    with worker_process(enterprise_runtime.dsn, tenant):
        expired = wait_for_run(client, owner, expiring["id"], lambda row: row["status"] == "cancelled")
        stopped = wait_for_run(client, owner, revoked["id"], lambda row: row["status"] == "cancelled")
    assert expired["stop_reason"] == "deadline_exceeded" and expired["steps"][0]["attempt"] == 0
    assert stopped["stop_reason"] == "requester_revoked" and stopped["steps"][0]["attempt"] == 0
    assert store.claim(tenant, "remaining-worker", 10) is None


def test_pinned_workflow_preserves_the_canonical_number_representation(enterprise_runtime):
    client = enterprise_runtime.client
    tenant, owner = enterprise_runtime.create_tenant()
    value = {"scientific": 1e20, "negative_zero": -0.0, "ordinary": 4.5}
    published = definition(client, owner, [step("exact-numbers", document=value)])
    assert published.status_code == 201, published.text
    pinned = client.get(f"{RUNTIME}/workflow-definitions/supply/1", headers=owner).json()
    assert pinned["fingerprint"] == published.json()["fingerprint"]
    assert digest(pinned["definition"]["steps"][0]["payload"]["document"]) == digest(value)
    queued = launch(client, owner).json()
    with worker_process(enterprise_runtime.dsn, tenant):
        result = wait_for_run(client, owner, queued["id"], lambda row: row["status"] == "succeeded")
    assert result["steps"][0]["result"]["observed_sha256"] == digest(value)
