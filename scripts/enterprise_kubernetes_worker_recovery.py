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
deployment = fixture.DEPLOYMENT + "-worker"
test_toleration_seconds = 5


def scheduled_workers(node):
    selector = f"app.kubernetes.io/instance={fixture.RELEASE},app.kubernetes.io/component=worker"
    pods = fixture.kubedata("get", "pods", "-l", selector)["items"]
    return [
        pod for pod in pods
        if pod["spec"].get("nodeName") == node and "deletionTimestamp" not in pod["metadata"]
    ]


def is_ready(pod):
    return any(condition["type"] == "Ready" and condition["status"] == "True"
               for condition in pod["status"].get("conditions", []))


def ready_workers(node):
    return {pod["metadata"]["uid"] for pod in scheduled_workers(node) if is_ready(pod)}


def successful_worker(result):
    assert result["result"]["match"] is True and result["fence"] == 1
    attempt, = result["attempts"]
    assert attempt["status"] == "succeeded" and attempt["fence"] == 1 and not attempt["effect_started"]
    return attempt["worker_id"]


def observe_recovery(http, headers, job_id, stop, original_primary):
    stages = {}
    finished_worker = None
    deadline = stop + 150
    expected_stages = {"node_not_ready", "first_replacement_scheduled", "first_replacement_ready",
                       "verified_result", "full_pool_ready"}
    while time.monotonic() < deadline:
        if "node_not_ready" not in stages:
            node = fixture.kubedata("get", "node", secondary)
            if any(c["type"] == "Ready" and c["status"] in ("False", "Unknown")
                   for c in node["status"]["conditions"]):
                stages["node_not_ready"] = time.monotonic()
        pods = {pod["metadata"]["uid"]: pod for pod in scheduled_workers(primary)}
        new_pods = set(pods) - original_primary
        if new_pods:
            stages.setdefault("first_replacement_scheduled", time.monotonic())
        ready = {uid for uid, pod in pods.items() if is_ready(pod)}
        if ready & new_pods:
            stages.setdefault("first_replacement_ready", time.monotonic())
        if len(ready) == 2:
            stages.setdefault("full_pool_ready", time.monotonic())
        if finished_worker is None:
            result = http.get(f"/v1/runtime/jobs/{job_id}", headers=headers).raise_for_status().json()
            if result["status"] == "succeeded":
                finished_worker = successful_worker(result)
                stages["verified_result"] = time.monotonic()
        if expected_stages == stages.keys() and len(ready) == 2:
            return stages, ready, finished_worker
        time.sleep(0.8)
    raise RuntimeError("The disposable worker node and its queued result did not recover.")


def enqueue(http, headers, label):
    document = {"qualification": label, "probe": uuid4().hex}
    return http.post("/v1/runtime/jobs", headers=headers, json={
        "idempotency_key": uuid4().hex, "kind": "digest.verify.v1",
        "payload": {"document": document, "expected_sha256": digest(document)},
    }).raise_for_status().json()


def patch_fixture_scheduling(*, preferred_node=None):
    spec = {"tolerations": [{
        "key": f"node.kubernetes.io/{event}", "operator": "Exists",
        "effect": "NoExecute", "tolerationSeconds": test_toleration_seconds,
    } for event in ("not-ready", "unreachable")]}
    if preferred_node:
        spec["affinity"] = {"nodeAffinity": {"preferredDuringSchedulingIgnoredDuringExecution": [{
            "weight": 100, "preference": {"matchExpressions": [{
                "key": "kubernetes.io/hostname", "operator": "In", "values": [preferred_node],
            }]},
        }]}}
    patch = {"spec": {"template": {"spec": spec}}}
    fixture.kube("patch", "deployment", deployment, "--type=merge", "-p", json.dumps(patch))
    fixture.kube("rollout", "status", "deployment/" + deployment, "--timeout=115s", timeout=130)


def establish_survivor(helm, admin):
    chart = fixture.ROOT / "deploy" / "helm" / "syndra-enterprise"
    fixture.call((str(helm), "upgrade", fixture.RELEASE, str(chart), "--kube-context", primary,
                  "--namespace", fixture.NAMESPACE, "--reuse-values", "--wait", "--wait-for-jobs",
                  "--timeout", "180s", "--set", "worker.replicas=1,worker.spreadAcrossNodes=true"), timeout=195)
    deployed = fixture.kubedata("get", "deployment", deployment)["spec"]
    constraint, = deployed["template"]["spec"]["topologySpreadConstraints"]
    expected = {
        "maxSkew": 1,
        "topologyKey": "kubernetes.io/hostname",
        "whenUnsatisfiable": "ScheduleAnyway",
        "labelSelector": deployed["selector"],
    }
    assert all(constraint.get(key) == value for key, value in expected.items())
    patch_fixture_scheduling()
    original = ready_workers(primary)
    if len(original) != 1:
        raise RuntimeError("The spread fixture needs one ready worker before adding the second node.")
    headers = {"Authorization": "Bearer " + fixture.fixture_workload(admin)}
    with fixture.studio_forward() as http:
        job = enqueue(http, headers, "sole-primary-worker")
        fixture.wait_for_job(http, headers, job["id"])
        receipt = http.get(f"/v1/runtime/jobs/{job['id']}", headers=headers).raise_for_status().json()
        worker_id = successful_worker(receipt)
    return original, worker_id


def database_intervals(admin, job_id, expected_worker):
    if not isinstance(job_id, str) or not re.fullmatch(r"[0-9a-f]{32}", job_id):
        raise RuntimeError("The disposable runtime returned an unexpected job identifier.")
    # This digest handler leaves heartbeat_at at the PostgreSQL claim timestamp.
    result = fixture.psql(admin, f"""
        SELECT attempt.worker_id, EXTRACT(epoch FROM (j.heartbeat_at - j.created_at)),
               EXTRACT(epoch FROM (attempt.finished_at - j.heartbeat_at))
        FROM syndra_enterprise.runtime_jobs j
        JOIN syndra_enterprise.audit_events claimed ON claimed.tenant_id = j.tenant_id
            AND claimed.target_id = j.id AND claimed.kind = 'runtime.job.claimed'
        JOIN syndra_enterprise.runtime_attempts attempt ON attempt.tenant_id = j.tenant_id
            AND attempt.job_id = j.id AND attempt.status = 'succeeded'
        WHERE j.tenant_id = 'qualification' AND j.id = '{job_id}' AND attempt.fence = 1
            AND j.kind = 'digest.verify.v1'
            AND claimed.actor_id = attempt.worker_id AND NOT attempt.effect_started;
    """)
    worker, enqueue_to_claim, claim_to_finish = result.split("|")
    assert worker == expected_worker
    return {"enqueue_to_first_claim": float(enqueue_to_claim), "first_claim_to_finish": float(claim_to_finish)}


def exercise(revision, *, spread_helm=None):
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
    api = f"syndra-enterprise-service:qual-{revision[:8]}"
    image_labels = json.loads(fixture.call(("docker", "image", "inspect", api, "--format", "{{json .Config.Labels}}")))
    if image_labels.get("org.opencontainers.image.revision") != revision:
        raise RuntimeError("The local API image does not match the fixture revision.")
    admin = fixture.get_dsn("syndra-migration-db")[1]
    original_primary, survivor_worker = establish_survivor(spread_helm, admin) if spread_helm else (set(), None)
    fixture.call(("minikube", "-p", primary, "node", "add"), timeout=270)
    fixture.kube("wait", "--for=condition=Ready", "node/" + secondary, "--timeout=160s", timeout=175)
    nodes = sorted(node["metadata"]["name"] for node in fixture.kubedata("get", "nodes")["items"])
    if nodes != [primary, secondary]:
        raise RuntimeError("The disposable test cluster must have exactly the expected two nodes.")
    fixture.call(("minikube", "-p", primary, "image", "load", api), timeout=160)
    if spread_helm:
        fixture.kube("scale", "deployment/" + deployment, "--replicas=2")
        fixture.kube("rollout", "status", "deployment/" + deployment, "--timeout=115s", timeout=130)
        initial_secondary = ready_workers(secondary)
        if len(initial_secondary) != 1 or ready_workers(primary) != original_primary:
            raise RuntimeError("The spread fixture did not observe one ready worker per node with the original surviving pod.")
    else:
        patch_fixture_scheduling(preferred_node=secondary)
        initial_secondary = ready_workers(secondary)
        if len(initial_secondary) != 2 or ready_workers(primary):
            raise RuntimeError("Both worker replicas must start on the disposable secondary node.")

    headers = {"Authorization": "Bearer " + fixture.fixture_workload(admin)}
    with fixture.studio_forward() as http:
        pre = enqueue(http, headers, "before-worker-node-stop")
        fixture.wait_for_job(http, headers, pre["id"])
        stop = time.monotonic()
        fixture.call(("minikube", "-p", primary, "node", "stop", secondary), timeout=85)
        stop_returned = time.monotonic()
        assert fixture.call(("docker", "inspect", "--format", "{{.State.Running}}", secondary)).strip() == b"false"
        assert http.get("/v1/me", headers=headers).raise_for_status().json()["role"] == "service_agent"
        queued = enqueue(http, headers, "worker-node-unavailable")
        admitted = time.monotonic()
        assert queued["status"] == "queued"
        stages, recovered, finished_worker = observe_recovery(http, headers, queued["id"], stop, original_primary)

    assert not initial_secondary & recovered
    assert original_primary <= recovered
    if spread_helm and finished_worker != survivor_worker:
        raise RuntimeError("The outage job did not complete on the same worker process observed on the surviving node.")
    assert fixture.kubedata("get", "pod", "postgres-fixture")["metadata"]["uid"] == postgres["metadata"]["uid"]
    return {
        "source_commit": revision, "profile": primary, "nodes_before_interruption": len(nodes),
        "worker_spread_profile": "hostname-schedule-anyway" if spread_helm else "fixture-colocated-secondary",
        "primary_initial_workers": len(original_primary), "secondary_initial_workers": len(initial_secondary),
        "primary_recovered_workers": len(recovered),
        "job_finished_on_original_primary_worker": finished_worker == survivor_worker if spread_helm else None,
        "unchanged_primary_database_pod": True, "authenticated_api_during_node_loss": True,
        "job_submission_status": queued["status"], "job_attempts_succeeded": 1,
        "fixture_eviction_toleration_seconds": test_toleration_seconds,
        "node_stop_to_not_ready_s": round(stages["node_not_ready"] - stop, 3),
        "node_stop_to_verified_result_s": round(stages["verified_result"] - stop, 3),
        "host_monotonic_seconds_after_stop": {
            "node_stop_returned": round(stop_returned - stop, 3),
            "job_admitted": round(admitted - stop, 3),
            **{stage: round(observed - stop, 3) for stage, observed in stages.items()},
        },
        "database_intervals_seconds": database_intervals(admin, queued["id"], finished_worker),
        "effect_reconciliation": "This new job verifies a digest and has no external effect or prior worker lease.",
        "sampling": "Host stages are first observations. The digest intervals use PostgreSQL enqueue, claim and finish timestamps.",
        "scope": "A two-node Minikube fixture on one workstation. The secondary worker node stopped while the original PostgreSQL and control-plane node stayed online.",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--spread", action="store_true", help="Exercise the optional Helm worker spread policy.")
    parser.add_argument("--helm", type=Path, help="Verified Helm executable for --spread.")
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9a-f]{40}", args.revision):
        parser.error("Supply the full lowercase application commit identity.")
    if args.spread and args.helm is None:
        parser.error("--spread requires --helm.")
    value = exercise(args.revision, spread_helm=args.helm.resolve(strict=True) if args.spread else None)
    args.output.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n", encoding="utf-8")
