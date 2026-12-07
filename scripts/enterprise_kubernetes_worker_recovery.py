"""Exercise API continuity and worker rescheduling in the owned two-node lab."""
from __future__ import annotations

import argparse
import json
import os
import re
import time
from pathlib import Path
from uuid import uuid4

from scripts import enterprise_kubernetes_acceptance as fixture
from agentbus.enterprise.runtime.models import digest

primary = fixture.FRESH_CONTEXT
secondary = primary + "-m02"


def scheduled_workers(node):
    pods = fixture.kubedata("get", "pods", "-l", "app.kubernetes.io/component=worker")["items"]
    return [
        pod for pod in pods
        if pod["spec"].get("nodeName") == node and "deletionTimestamp" not in pod["metadata"]
    ]


def is_ready(pod):
    return any(condition["type"] == "Ready" and condition["status"] == "True"
               for condition in pod["status"].get("conditions", []))


def ready_workers(node):
    return [pod["metadata"]["name"] for pod in scheduled_workers(node) if is_ready(pod)]


def observe_recovery(http, headers, job_id, stop):
    stages = {}
    deadline = stop + 150
    while time.monotonic() < deadline:
        if "node_not_ready" not in stages:
            node = fixture.kubedata("get", "node", secondary)
            if any(c["type"] == "Ready" and c["status"] in ("False", "Unknown")
                   for c in node["status"]["conditions"]):
                stages["node_not_ready"] = time.monotonic()
        pods = scheduled_workers(primary)
        if pods:
            stages.setdefault("first_replacement_scheduled", time.monotonic())
        replacements = [pod["metadata"]["name"] for pod in pods if is_ready(pod)]
        if replacements:
            stages.setdefault("first_replacement_ready", time.monotonic())
        if "verified_result" not in stages:
            result = http.get(f"/v1/runtime/jobs/{job_id}", headers=headers).raise_for_status().json()
            if result["status"] == "succeeded":
                assert result["result"]["match"] is True and result["fence"] == 1
                stages["verified_result"] = time.monotonic()
        if len(stages) == 4 and len(replacements) == 2:
            return stages, replacements
        time.sleep(0.8)
    raise RuntimeError("The disposable worker node and its queued result did not recover.")


def enqueue(http, headers, label):
    document = {"qualification": label, "probe": uuid4().hex}
    return http.post("/v1/runtime/jobs", headers=headers, json={
        "idempotency_key": uuid4().hex, "kind": "digest.verify.v1",
        "payload": {"document": document, "expected_sha256": digest(document)},
    }).raise_for_status().json()


def exercise(revision):
    fixture.CONTEXT = primary
    expected_config = fixture.ROOT / ".tmp/architecture-kubeconfig.yaml"
    if Path(os.environ.get("KUBECONFIG", "")).resolve() != expected_config.resolve():
        raise RuntimeError("Set KUBECONFIG to the dedicated local architecture fixture.")
    names = [node["metadata"]["name"] for node in fixture.kubedata("get", "nodes")["items"]]
    if names != [primary]:
        raise RuntimeError("Start from the qualified single-node Minikube fixture.")
    postgres = fixture.kubedata("get", "pod", "postgres-fixture")
    if postgres["spec"]["nodeName"] != primary:
        raise RuntimeError("The fixture database must be on the surviving node.")
    fixture.call(("minikube", "-p", primary, "node", "add"), timeout=270)
    fixture.kube("wait", "--for=condition=Ready", "node/" + secondary, "--timeout=160s", timeout=175)
    nodes = sorted(node["metadata"]["name"] for node in fixture.kubedata("get", "nodes")["items"])
    if nodes != [primary, secondary]:
        raise RuntimeError("The disposable test cluster must have exactly the expected two nodes.")
    api = f"syndra-enterprise-service:qual-{revision[:8]}"
    fixture.call(("minikube", "-p", primary, "image", "load", api), timeout=160)
    config = {"spec": {"template": {"spec": {
        "affinity": {"nodeAffinity": {"preferredDuringSchedulingIgnoredDuringExecution": [{
            "weight": 100, "preference": {"matchExpressions": [{
                "key": "kubernetes.io/hostname", "operator": "In", "values": [secondary],
            }]},
        }]}},
        "tolerations": [{
            "key": f"node.kubernetes.io/{event}", "operator": "Exists",
            "effect": "NoExecute", "tolerationSeconds": 5,
        } for event in ("not-ready", "unreachable")],
    }}}}
    deployment = fixture.DEPLOYMENT + "-worker"
    fixture.kube("patch", "deployment", deployment, "--type=merge", "-p", json.dumps(config))
    fixture.kube("rollout", "status", "deployment/" + deployment, "--timeout=115s", timeout=130)
    original = ready_workers(secondary)
    if len(original) != 2 or ready_workers(primary):
        raise RuntimeError("Both worker replicas must start on the disposable secondary node.")
    admin = fixture.get_dsn("syndra-migration-db")[1]
    headers = {"Authorization": "Bearer " + fixture.fixture_workload(admin)}
    with fixture.studio_forward() as http:
        pre = enqueue(http, headers, "before-worker-node-stop")
        fixture.wait_for_job(http, headers, pre["id"])
        stop = time.monotonic()
        fixture.call(("minikube", "-p", primary, "node", "stop", secondary), timeout=85)
        assert http.get("/v1/me", headers=headers).raise_for_status().json()["role"] == "service_agent"
        queued = enqueue(http, headers, "worker-node-unavailable")
        admitted = time.monotonic()
        reported_status = queued["status"]
        stages, replacements = observe_recovery(http, headers, queued["id"], stop)
    assert not set(original) & set(replacements)
    assert fixture.kubedata("get", "pod", "postgres-fixture")["metadata"]["uid"] == postgres["metadata"]["uid"]
    if not isinstance(queued["id"], str) or not re.fullmatch(r"[0-9a-f]{32}", queued["id"]):
        raise RuntimeError("The disposable runtime returned an unexpected job identifier.")
    job_id = queued["id"]
    queue_and_execution = fixture.psql(admin, f"""
        SELECT EXTRACT(epoch FROM (claimed.created_at - j.created_at)),
               EXTRACT(epoch FROM (attempt.finished_at - claimed.created_at))
        FROM syndra_enterprise.runtime_jobs j
        JOIN syndra_enterprise.audit_events claimed ON claimed.tenant_id = j.tenant_id
            AND claimed.target_id = j.id AND claimed.kind = 'runtime.job.claimed'
        JOIN syndra_enterprise.runtime_attempts attempt ON attempt.tenant_id = j.tenant_id
            AND attempt.job_id = j.id AND attempt.status = 'succeeded'
        WHERE j.tenant_id = 'qualification' AND j.id = '{job_id}' AND attempt.fence = 1;
    """)
    enqueue_to_claim, claim_to_finish = (float(value) for value in queue_and_execution.split("|"))
    return {
        "source_commit": revision, "profile": primary, "nodes_before_interruption": len(nodes),
        "secondary_initial_workers": len(original), "primary_recovered_workers": len(replacements),
        "unchanged_primary_database_pod": True, "authenticated_api_during_node_loss": True,
        "job_submission_status": reported_status, "job_attempts_succeeded": 1,
        "node_stop_to_not_ready_s": round(stages["node_not_ready"] - stop, 3),
        "node_stop_to_verified_result_s": round(stages["verified_result"] - stop, 3),
        "host_monotonic_seconds_after_stop": {
            "job_admitted": round(admitted - stop, 3),
            **{stage: round(observed - stop, 3) for stage, observed in stages.items()},
        },
        "database_intervals_seconds": {
            "enqueue_to_first_claim": enqueue_to_claim,
            "first_claim_to_finish": claim_to_finish,
        },
        "effect_reconciliation": "The new job verifies a digest and never starts an external effect.",
        "scope": "A two-node Minikube fixture on one workstation. The secondary worker node stopped while the original PostgreSQL and control-plane node stayed online.",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9a-f]{40}", args.revision):
        parser.error("Supply the full lowercase application commit identity.")
    value = exercise(args.revision)
    args.output.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n", encoding="utf-8")
