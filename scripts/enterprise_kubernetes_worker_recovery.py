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


def ready_workers(node):
    pods = fixture.kubedata("get", "pods", "-l", "app.kubernetes.io/component=worker")["items"]
    return [
        pod["metadata"]["name"]
        for pod in pods
        if pod["spec"].get("nodeName") == node
        and "deletionTimestamp" not in pod["metadata"]
        and any(condition["type"] == "Ready" and condition["status"] == "True"
                for condition in pod["status"].get("conditions", []))
    ]


def wait_node_loss():
    end = time.monotonic() + 130
    while time.monotonic() < end:
        node = fixture.kubedata("get", "node", secondary)
        if any(c["type"] == "Ready" and c["status"] in ("False", "Unknown")
               for c in node["status"]["conditions"]):
            return
        time.sleep(2)
    raise RuntimeError("The control plane did not observe the disposable worker node loss.")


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
        reported_status = queued["status"]
        wait_node_loss()
        detected = time.monotonic()
        fixture.kube("rollout", "status", "deployment/" + deployment, "--timeout=100s", timeout=110)
        fixture.wait_for_job(http, headers, queued["id"])
        end = time.monotonic()
    deadline = time.monotonic() + 45
    replacements = ready_workers(primary)
    while len(replacements) < 2 and time.monotonic() < deadline:
        time.sleep(1)
        replacements = ready_workers(primary)
    assert len(replacements) == 2
    assert not set(original) & set(replacements)
    assert fixture.kubedata("get", "pod", "postgres-fixture")["metadata"]["uid"] == postgres["metadata"]["uid"]
    if not isinstance(queued["id"], str) or not re.fullmatch(r"[0-9a-f]{32}", queued["id"]):
        raise RuntimeError("The disposable runtime returned an unexpected job identifier.")
    assert fixture.psql(admin, "SELECT count(*) FROM syndra_enterprise.runtime_attempts "
                          f"WHERE tenant_id='qualification' AND job_id='{queued['id']}' AND status='succeeded';") == "1"
    return {
        "source_commit": revision, "profile": primary, "nodes_before_interruption": len(nodes),
        "secondary_initial_workers": len(original), "primary_recovered_workers": len(replacements),
        "unchanged_primary_database_pod": True, "authenticated_api_during_node_loss": True,
        "job_submission_status": reported_status, "job_attempts_succeeded": 1,
        "node_stop_to_not_ready_s": round(detected - stop, 3),
        "node_stop_to_verified_result_s": round(end - stop, 3),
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
