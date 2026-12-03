from contextlib import ExitStack
from copy import deepcopy
from dataclasses import replace
import json
import os
from threading import Lock

from fastapi import FastAPI, HTTPException, Request
import pytest

from agentbus.enterprise.audit import digest_json
from agentbus.enterprise.effects import KUBERNETES_SCALE_OPERATION, load_effect_connectors
from test_control_plane import action, add_agent, add_member, client, network_app, psycopg, success, tenants  # noqa: F401

NS = "owned-kubernetes"
NAME = "preview-controller"
TARGET = f"/apis/apps/v1/namespaces/{NS}/deployments/{NAME}"
UID = "3f1f1625-be85-404a-8e51-1dbe1f16a32d"
WRITER = "disposable-kubernetes-writer-01"
OBSERVER = "disposable-kubernetes-reader-01"
WRITER_ENV = "SYNDRA_EFFECT_KUBE_FIXTURE_WRITER"
OBSERVER_ENV = "SYNDRA_EFFECT_KUBE_FIXTURE_OBSERVER"


def _pointer(document, path):
    pieces = [piece.replace("~1", "/").replace("~0", "~") for piece in path.split("/")[1:]]
    for piece in pieces[:-1]:
        document = document[piece]
    return document, pieces[-1]


class OwnedDeployment:
    def __init__(self):
        self.lock = Lock()
        self.object = {
            "apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {"name": NAME, "namespace": NS, "uid": UID, "resourceVersion": "opaque-old", "generation": 1},
            "spec": {"replicas": 1, "template": {"metadata": {"labels": {"app": "fixture"}}}},
            "status": {},
        }
        self.attempts = self.commits = 0
        self.mode = ""

    def ready(self):
        with self.lock:
            count = self.object["spec"]["replicas"]
            self.object["status"] = {
                "observedGeneration": self.object["metadata"]["generation"], "replicas": count,
                "updatedReplicas": count, "readyReplicas": count, "availableReplicas": count,
            }
            self.object["metadata"]["resourceVersion"] = "opaque-status"

    def read(self):
        with self.lock:
            return deepcopy(self.object)

    def patch(self, instructions):
        with self.lock:
            self.attempts += 1
            if self.mode == "race":
                self.object["metadata"]["resourceVersion"] = "opaque-concurrent"
            edited = deepcopy(self.object)
            assert instructions[:4] == [
                {"op": "test", "path": path, "value": value} for path, value in (
                    ("/metadata/uid", UID), ("/metadata/resourceVersion", "opaque-old"),
                    ("/metadata/generation", 1), ("/spec/replicas", 1),
                )
            ]
            for item in instructions:
                pointer, key = _pointer(edited, item["path"])
                if item["op"] == "test":
                    if pointer[key] != item["value"]:
                        raise HTTPException(422, "JSON Patch test failed")
                else:
                    assert (item["op"], item["path"]) in {
                        ("replace", "/spec/replicas"), ("add", "/metadata/annotations"),
                    }
                    pointer[key] = item["value"]
            edited["metadata"]["generation"] += 1
            edited["metadata"]["resourceVersion"] = "opaque-applied"
            self.object = edited
            self.commits += 1
            if self.mode == "ack_lost":
                raise HTTPException(503, "Response lost after commit")
            return deepcopy(edited)


@pytest.fixture
def accounts(tenants, tmp_path, monkeypatch):
    target = OwnedDeployment()
    peer = FastAPI()

    @peer.get(TARGET)
    def read(request: Request):
        if request.headers.get("authorization") != "Bearer " + OBSERVER:
            raise HTTPException(403)
        return target.read()

    @peer.patch(TARGET)
    async def patch(request: Request):
        if request.headers.get("authorization") != "Bearer " + WRITER:
            raise HTTPException(403)
        assert request.headers["content-type"] == "application/json-patch+json"
        return target.patch(await request.json())

    (alpha, beta), settings = tenants
    monkeypatch.setenv(WRITER_ENV, WRITER)
    monkeypatch.setenv(OBSERVER_ENV, OBSERVER)
    with ExitStack() as stack:
        origin = stack.enter_context(network_app(peer))
        catalog = tmp_path / "kubernetes-local.json"
        catalog.write_text(json.dumps([{
            "kind": "kubernetes_scale", "tenant": alpha["tenant_id"], "name": "owned-kube", "revision": "1",
            "origin": origin, "namespace": NS, "deployments": [NAME],
            "writer_credential_env": WRITER_ENV, "observer_credential_env": OBSERVER_ENV,
        }]), encoding="utf-8")
        settings = replace(settings, effect_connectors=str(catalog))
        enterprise = stack.enter_context(network_app(settings))
        owner = stack.enter_context(client(enterprise, alpha["credential"]["token"]))
        outsider = stack.enter_context(client(enterprise, beta["credential"]["token"]))
        reviewer = stack.enter_context(client(enterprise, add_member(owner, "deployment-reviewer", "approver")))
        agent, token = add_agent(owner, KUBERNETES_SCALE_OPERATION)
        operator = stack.enter_context(client(enterprise, token["token"]))
        success(owner.post("/v1/policies", json={"rules": [{
            "name": "Review the exact Deployment scale", "operation": KUBERNETES_SCALE_OPERATION,
            "effect": "REQUIRE_APPROVAL", "approval_stages": [{"role": "approver"}],
        }]}), 201)
        yield dict(target=target, origin=origin, settings=settings, owner=owner, outsider=outsider, reviewer=reviewer,
                   operator=operator, agent=agent, tenant=alpha["tenant_id"])


def _form(accounts, key, *, revision="opaque-old", name=NAME, desired=2):
    return action(accounts["agent"], KUBERNETES_SCALE_OPERATION, key, resource=f"deployment:owned-kube:{name}",
                  arguments={"uid": UID, "resource_version": revision, "expected_replicas": 1, "replicas": desired})


def _approve(accounts, key, **kwargs):
    operator = accounts["operator"]
    identifier = success(operator.post("/v1/actions/submit", json=_form(accounts, key, **kwargs)))["id"]
    path = f"/v1/actions/{identifier}"
    assert operator.post(path + "/execute").status_code == 409
    assert success(accounts["reviewer"].post(path + "/approvals", json={"decision": "approve"}))["state"] == "READY"
    return path


def _expire(accounts, path):
    with psycopg.connect(os.environ["SYNDRA_ENTERPRISE_TEST_ADMIN_DSN"]) as database:
        database.execute(
            """UPDATE syndra_enterprise.verified_effect_intents SET deadline_at = clock_timestamp() - interval '1 second'
               WHERE tenant_id = %s AND action_id = %s""", (accounts["tenant"], path.rsplit("/", 1)[1]),
        )


def _proof(owner, path):
    receipt = success(owner.get(path + "/receipt"))
    assert receipt["sha256"] == digest_json(receipt["receipt"])
    assert all(value not in json.dumps(receipt) for value in (WRITER, OBSERVER))
    return receipt["receipt"]["observation"]


def test_deployment_scale_requires_independent_readiness_after_lost_ack(accounts, monkeypatch):
    target, owner, outsider, operator = (accounts[name] for name in ("target", "owner", "outsider", "operator"))
    assert success(owner.get("/v1/effect-connectors"))["items"][0]["operation"] == KUBERNETES_SCALE_OPERATION
    assert success(outsider.get("/v1/effect-connectors"))["items"] == []
    assert operator.post("/v1/actions/submit", json=_form(accounts, "bad-deployment", name="foreign")).status_code == 422
    with pytest.raises(ValueError, match="preview-only origin"):
        load_effect_connectors(accounts["settings"].effect_connectors, preview=False)
    with client(accounts["origin"], WRITER) as writer, client(accounts["origin"], OBSERVER) as observer:
        assert writer.get(TARGET).status_code == 403
        assert observer.patch(TARGET, json=[]).status_code == 403

    path = _approve(accounts, "scale-verified")
    target.mode = "ack_lost"
    assert success(operator.post(path + "/execute"))["state"] == "DISPATCHED"
    assert outsider.get(path).status_code == 404
    observed = target.read()
    assert target.attempts == target.commits == 1 and observed["spec"]["replicas"] == 2
    assert success(owner.post(path + "/reconcile"))["state"] == "DISPATCHED"
    target.ready()
    monkeypatch.delenv(WRITER_ENV)
    assert success(owner.post(path + "/reconcile"))["verification_state"] == "VERIFIED_SUCCESS"
    proof = _proof(owner, path)
    assert proof["phase"] == "READY"
    assert proof["applied_generation"] == proof["controller_observed_generation"] == 2
    assert proof["annotation_digest"] == digest_json(json.loads(next(iter(observed["metadata"]["annotations"].values()))))
    assert target.attempts == 1


def test_stale_preflight_settles_read_only_conflict(accounts):
    path = _approve(accounts, "scale-stale", revision="stale-version")
    assert success(accounts["operator"].post(path + "/execute"))["verification_state"] == "CONFLICT"
    proof = _proof(accounts["owner"], path)
    assert proof["phase"] == "PRECONDITION_CONFLICT" and not proof["patch_attempted"]
    assert accounts["target"].read()["spec"]["replicas"] == 1 and accounts["target"].attempts == 0


def test_failed_json_patch_without_marker_remains_uncertain(accounts):
    path = _approve(accounts, "scale-race")
    target = accounts["target"]
    target.mode = "race"
    assert success(accounts["operator"].post(path + "/execute"))["state"] == "DISPATCHED"
    assert target.attempts == 1 and target.commits == 0 and target.read()["spec"]["replicas"] == 1
    _expire(accounts, path)
    owner = accounts["owner"]
    assert success(owner.post(path + "/reconcile"))["verification_state"] == "UNCERTAIN"
    assert _proof(owner, path)["reason"] == "operation_marker_missing"
    assert target.attempts == 1


def test_applied_scale_without_readiness_at_deadline_is_partial(accounts):
    target, owner, operator = (accounts[name] for name in ("target", "owner", "operator"))
    path = _approve(accounts, "scale-unready", desired=0)
    assert success(operator.post(path + "/execute"))["state"] == "DISPATCHED"
    assert target.read()["spec"]["replicas"] == 0 and target.commits == 1
    _expire(accounts, path)
    assert success(owner.post(path + "/reconcile"))["verification_state"] == "PARTIAL_SUCCESS"
    proof = _proof(owner, path)
    assert proof["phase"] == "READINESS_DEADLINE" and proof["patch_observed"] and target.attempts == 1
