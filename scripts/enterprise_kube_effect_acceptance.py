"""Exercise the scale connector on the dedicated loopback Minikube profile."""
from __future__ import annotations

import argparse
from base64 import b64decode
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from agentbus.enterprise.effects import EffectProbe, KUBERNETES_SCALE_OPERATION
from agentbus.enterprise.kubernetes_effect import KubernetesScaleConnector

PROFILE = "syndra-kube-effect-qual"
NAME = "scale-fixture"
DENIED = "outside-fixture"
WRITER = "SYNDRA_QUAL_KUBE_WRITER"
OBSERVER = "SYNDRA_QUAL_KUBE_OBSERVER"


def _deployment(namespace: str, name: str, image: str) -> dict:
    labels = {"app": name}
    return {
        "apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"namespace": namespace, "name": name},
        "spec": {"replicas": 0, "selector": {"matchLabels": labels}, "template": {
            "metadata": {"labels": labels}, "spec": {
                "automountServiceAccountToken": False,
                "containers": [{
                    "name": "pause", "image": image, "imagePullPolicy": "Never",
                    "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                        "runAsNonRoot": True, "runAsUser": 65534, "capabilities": {"drop": ["ALL"]}},
                }],
            },
        }},
    }


def _roles(namespace: str) -> list[dict]:
    resources = []
    for name, verb in (("effect-writer", "patch"), ("effect-observer", "get")):
        metadata = {"namespace": namespace, "name": name}
        resources.extend([
            {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": metadata},
            {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "Role", "metadata": metadata,
             "rules": [{"apiGroups": ["apps"], "resources": ["deployments"], "resourceNames": [NAME], "verbs": [verb]}]},
            {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding", "metadata": metadata,
             "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": name},
             "subjects": [{"kind": "ServiceAccount", "name": name, "namespace": namespace}]},
        ])
    return resources


def _probe(connector: KubernetesScaleConnector, deployment: dict, count: int, *, stale: bool = False) -> EffectProbe:
    uid, revision = (deployment["metadata"][name] for name in ("uid", "resourceVersion"))
    return EffectProbe(
        tenant_id=connector.tenant, action_id=uuid4().hex, connector_id=connector.name,
        connector_revision=connector.revision, connector_digest=connector.profile_digest,
        approval_fingerprint="a" * 64, operation_id=uuid4().hex, workflow_job_id=None,
        deadline_at=datetime.now(timezone.utc) + timedelta(seconds=100),
        verification_fence=1, verification_dispatched_at=datetime.now(timezone.utc),
        operation=KUBERNETES_SCALE_OPERATION, resource=f"deployment:{connector.name}:{NAME}",
        arguments={"uid": uid, "resource_version": "0" if stale else revision,
                   "expected_replicas": deployment["spec"]["replicas"], "replicas": count},
        traceparent=None,
    )


def _run(kubeconfig: Path, image: str) -> dict:
    if not re.fullmatch(r"registry.k8s.io/pause:[0-9]+(?:\.[0-9]+){1,2}", image):
        raise ValueError("Select a cached Kubernetes pause image")
    base = ("kubectl", "--kubeconfig", str(kubeconfig.resolve(strict=True)), "--context", PROFILE)

    def command(*args, stdin=None, timeout=90):
        result = subprocess.run([*base, *args], input=stdin, capture_output=True, text=True, timeout=timeout, check=False)
        if result.returncode:
            raise RuntimeError(f"kubectl {args[0]} failed with status {result.returncode}")
        return result.stdout

    view = json.loads(command("config", "view", "--minify", "--flatten", "--raw", "-o", "json"))
    context, = view["contexts"]
    cluster, = view["clusters"]
    context_name = context["name"]
    origin = cluster["cluster"]["server"]
    address = urlsplit(origin)
    if (context_name != PROFILE or cluster["name"] != PROFILE or address.scheme != "https"
            or not address.hostname or not ipaddress.ip_address(address.hostname).is_loopback):
        raise ValueError("Use the dedicated loopback-only Minikube context")
    ca = b64decode(cluster["cluster"]["certificate-authority-data"], validate=True)
    nodes = json.loads(command("get", "nodes", "-o", "json"))["items"]
    if len(nodes) != 1 or nodes[0]["metadata"]["name"] != PROFILE:
        raise ValueError("Expected the dedicated single-node Minikube fixture")
    version = json.loads(command("version", "-o", "json"))["serverVersion"]["gitVersion"]

    namespace = "syndra-scale-" + uuid4().hex[:10]
    command("create", "namespace", namespace)
    try:
        manifest = {"apiVersion": "v1", "kind": "List", "items": [
            _deployment(namespace, NAME, image), _deployment(namespace, DENIED, image), *_roles(namespace),
        ]}
        command("create", "-f", "-", stdin=json.dumps(manifest))
        command("-n", namespace, "rollout", "status", f"deployment/{NAME}", "--timeout=45s")
        os.environ[WRITER] = command("-n", namespace, "create", "token", "effect-writer", "--duration=10m").strip()
        os.environ[OBSERVER] = command("-n", namespace, "create", "token", "effect-observer", "--duration=10m").strip()

        with TemporaryDirectory(prefix="kube-effect-ca-") as temporary:
            ca_file = Path(temporary) / "api-ca.pem"
            ca_file.write_bytes(ca)
            connector = KubernetesScaleConnector.model_validate({
                "kind": "kubernetes_scale", "tenant": "qualification", "name": "owned-kube", "revision": "1",
                "origin": origin, "namespace": namespace, "deployments": [NAME],
                "ca_file": str(ca_file), "ca_sha256": sha256(ca).hexdigest(),
                "writer_credential_env": WRITER, "observer_credential_env": OBSERVER,
            })
            route = f"/apis/apps/v1/namespaces/{namespace}/deployments"
            writer = {"Authorization": "Bearer " + os.environ[WRITER]}
            observer = {"Authorization": "Bearer " + os.environ[OBSERVER]}
            patch_content = {"Content-Type": "application/json-patch+json", **writer}
            with httpx.Client(base_url=origin, verify=connector._tls_context, trust_env=False, timeout=5) as http:
                named = f"{route}/{NAME}"
                assert http.get(named, headers=writer).status_code == 403
                assert http.patch(named, headers={**patch_content, **observer}, json=[]).status_code == 403
                assert http.get(f"{route}/{DENIED}", headers=observer).status_code == 403
                assert http.patch(f"{route}/{DENIED}", headers=patch_content, json=[]).status_code == 403

                first = http.get(named, headers=observer).raise_for_status().json()
                stale = connector.dispatch(_probe(connector, first, 1, stale=True))
                assert stale is not None and stale.evidence["patch_attempted"] is False
                unchanged = http.get(named, headers=observer).raise_for_status().json()
                assert unchanged["spec"] == first["spec"]
                for key in ("uid", "generation", "annotations"):
                    assert unchanged["metadata"].get(key) == first["metadata"].get(key)
                rejected = http.patch(named, headers=patch_content, json=[
                    {"op": "test", "path": "/metadata/resourceVersion", "value": "0"},
                    {"op": "replace", "path": "/spec/replicas", "value": 1},
                ])
                assert rejected.status_code in (409, 422)
                assert http.get(named, headers=observer).raise_for_status().json()["spec"]["replicas"] == 0
                observations = []
                for count in (1, 0):
                    current = http.get(named, headers=observer).raise_for_status().json()
                    probe = _probe(connector, current, count)
                    assert connector.dispatch(probe) is None
                    limit = monotonic() + 40
                    while monotonic() < limit:
                        outcome = connector.observe(probe)
                        if outcome.outcome != "UNCERTAIN":
                            break
                        sleep(0.5)
                    else:
                        raise RuntimeError(f"Deployment did not settle replica count {count}: {outcome.evidence}")
                    assert outcome.outcome == "VERIFIED_SUCCESS", outcome
                    observations.append({"desired_replicas": count, "phase": outcome.evidence["phase"],
                                         "generation": outcome.evidence["applied_generation"]})
                latest = http.get(named, headers=observer).raise_for_status().json()
                assert latest["spec"]["replicas"] == 0
                markers = [name for name in latest["metadata"]["annotations"] if name.startswith("syndra.io/scale-")]
                assert len(markers) == 2
        return {
            "kubernetes": version, "profile": PROFILE, "disposable_namespace": True, "node_count": 1,
            "image": image, "separate_rbac_observer_and_writer": True, "denied_outside_named_target": True,
            "stale_precondition_never_patched": True, "kubernetes_patch_test_status": rejected.status_code,
            "verified_rollouts": observations, "retained_operation_markers": len(markers),
        }
    finally:
        os.environ.pop(WRITER, None)
        os.environ.pop(OBSERVER, None)
        command("delete", "namespace", namespace, "--wait=false", "--ignore-not-found=true")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = json.dumps(_run(args.kubeconfig, args.image), indent=2, sort_keys=True) + "\n"
    args.output.write_text(report, encoding="utf-8")
    print(report, end="")


if __name__ == "__main__":
    main()
