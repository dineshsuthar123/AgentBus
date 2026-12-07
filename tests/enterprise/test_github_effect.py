from base64 import b64decode, b64encode
from contextlib import ExitStack
from dataclasses import replace
from hashlib import sha256
import json
from threading import Lock

from fastapi import FastAPI, HTTPException, Request
import pytest

from agentbus.enterprise.audit import digest_json
from agentbus.enterprise.effects import GITHUB_COMMIT_OPERATION, load_effect_connectors
from test_control_plane import action, add_agent, add_member, client, network_app, success, tenants  # noqa: F401

HEAD = "a" * 40
COMMIT = "b" * 40
LATER = "c" * 40
PRIOR_TREE = "1" * 40
NEW_TREE = "2" * 40
BLOB = "3" * 40
NODE = "REF_fixture_branch"
FILE = "reviews.txt"
ORIGIN_ROOT = "/repos/owned/fixture"
WRITER_ENV = "SYNDRA_GITHUB_FIXTURE_WRITER"
OBSERVER_ENV = "SYNDRA_GITHUB_FIXTURE_OBSERVER"
WRITER = "disposable-github-writer-01"
OBSERVER = "disposable-github-reader-01"


class OwnedGitHub:
    def __init__(self):
        self.lock = Lock()
        self.head = HEAD
        self.commits = {HEAD: {"sha": HEAD, "tree": {"sha": PRIOR_TREE}, "parents": [], "message": "Baseline"}}
        self.trees = {PRIOR_TREE: [self.entry("README.txt", "4" * 40)]}
        self.blob = b""
        self.payload = None
        self.attempts = 0
        self.mode = "lost"

    @staticmethod
    def entry(path, oid):
        return {"path": path, "type": "blob", "mode": "100644", "sha": oid}

    def apply(self):
        with self.lock:
            data = self.payload
            assert self.head == data["expectedHeadOid"] == HEAD
            assert data["branch"] == {"id": NODE}
            addition, = data["fileChanges"]["additions"]
            assert addition["path"] == FILE
            self.blob = b64decode(addition["contents"], validate=True)
            assert self.blob == "reviewed café\n".encode("utf-8")
            message = data["message"]["headline"] + "\n\n" + data["message"]["body"]
            self.commits[COMMIT] = {"sha": COMMIT, "tree": {"sha": NEW_TREE}, "parents": [{"sha": HEAD}], "message": message}
            self.trees[NEW_TREE] = [*self.trees[PRIOR_TREE], self.entry(FILE, BLOB)]
            if self.mode == "partial":
                self.trees[NEW_TREE].append(self.entry("unexpected.txt", "5" * 40))
            if self.mode == "lost":
                self.commits[LATER] = {"sha": LATER, "tree": {"sha": NEW_TREE}, "parents": [{"sha": COMMIT}], "message": "Later"}
                self.head = LATER
            else:
                self.head = COMMIT


@pytest.fixture
def accounts(tenants, tmp_path, monkeypatch):
    target = OwnedGitHub()
    peer = FastAPI()

    def read_auth(request):
        if request.headers.get("authorization") != "Bearer " + OBSERVER:
            raise HTTPException(403)
        assert request.headers["x-github-api-version"] == "2026-03-10"

    @peer.get(ORIGIN_ROOT)
    def repository(request: Request):
        read_auth(request)
        return {"id": 21, "full_name": "owned/fixture"}

    @peer.get(ORIGIN_ROOT + "/git/ref/heads/main")
    def branch(request: Request):
        read_auth(request)
        return {"ref": "refs/heads/main", "node_id": NODE, "object": {"type": "commit", "sha": target.head}}

    @peer.get(ORIGIN_ROOT + "/git/commits/{oid}")
    def commit(oid: str, request: Request):
        read_auth(request)
        if oid not in target.commits:
            raise HTTPException(404)
        return target.commits[oid]

    @peer.get(ORIGIN_ROOT + "/git/trees/{oid}")
    def tree(oid: str, request: Request):
        read_auth(request)
        return {"sha": oid, "truncated": False, "tree": target.trees[oid]}

    @peer.get(ORIGIN_ROOT + "/git/blobs/" + BLOB)
    def blob(request: Request):
        read_auth(request)
        return {"sha": BLOB, "encoding": "base64", "content": b64encode(target.blob).decode(), "size": len(target.blob)}

    @peer.post("/graphql")
    async def mutation(request: Request):
        if request.headers.get("authorization") != "Bearer " + WRITER:
            raise HTTPException(403)
        payload = await request.json()
        assert "createCommitOnBranch" in payload["query"]
        target.payload = payload["variables"]["input"]
        target.attempts += 1
        if target.mode != "pending":
            target.apply()
        raise HTTPException(503, "No trusted write acknowledgment")

    (alpha, beta), settings = tenants
    monkeypatch.setenv(WRITER_ENV, WRITER)
    monkeypatch.setenv(OBSERVER_ENV, OBSERVER)
    with ExitStack() as stack:
        origin = stack.enter_context(network_app(peer))
        catalog = tmp_path / "github-effects.json"
        catalog.write_text(json.dumps([{
            "kind": "github_commit", "tenant": alpha["tenant_id"], "name": "github-fixture", "revision": "1", "origin": origin,
            "owner": "owned", "repository": "fixture", "repository_id": 21, "branch": "main",
            "branch_node_id": NODE, "file": FILE,
            "writer_credential_env": WRITER_ENV, "observer_credential_env": OBSERVER_ENV,
        }]), encoding="utf-8")
        settings = replace(settings, effect_connectors=str(catalog))
        url = stack.enter_context(network_app(settings))
        owner = stack.enter_context(client(url, alpha["credential"]["token"]))
        outsider = stack.enter_context(client(url, beta["credential"]["token"]))
        reviewer = stack.enter_context(client(url, add_member(owner, "github-reviewer", "approver")))
        agent, key = add_agent(owner, GITHUB_COMMIT_OPERATION)
        workload = stack.enter_context(client(url, key["token"]))
        success(owner.post("/v1/policies", json={"rules": [{
            "name": "Approve the exact GitHub update", "operation": GITHUB_COMMIT_OPERATION,
            "effect": "REQUIRE_APPROVAL", "approval_stages": [{"role": "approver"}],
        }]}), 201)
        yield dict(target=target, origin=origin, settings=settings, owner=owner, outsider=outsider,
                   reviewer=reviewer, agent=agent, workload=workload)


def _approve(accounts, *, head=HEAD):
    workload = accounts["workload"]
    form = action(accounts["agent"], GITHUB_COMMIT_OPERATION, "reviewed-github", resource="github:github-fixture:main",
                  arguments={"expected_head_oid": head, "content": "reviewed café\n"})
    submitted = success(workload.post("/v1/actions/submit", json=form))
    assert submitted["state"] == "PENDING_APPROVAL"
    path = f"/v1/actions/{submitted['id']}"
    assert workload.post(path + "/execute").status_code == 409
    assert success(accounts["reviewer"].post(path + "/approvals", json={"decision": "approve"}))["state"] == "READY"
    return path


def _receipt(owner, path):
    receipt = success(owner.get(path + "/receipt"))
    assert receipt["sha256"] == digest_json(receipt["receipt"])
    assert all(secret not in json.dumps(receipt) for secret in (WRITER, OBSERVER))
    return receipt["receipt"]["observation"]


@pytest.mark.parametrize(("mode", "outcome"), [("lost", "VERIFIED_SUCCESS"), ("partial", "PARTIAL_SUCCESS")])
def test_github_exact_commit_and_independent_tree_bytes(accounts, mode, outcome):
    target, owner, outsider, workload = (accounts[k] for k in ("target", "owner", "outsider", "workload"))
    assert success(owner.get("/v1/effect-connectors"))["items"][0]["operation"] == GITHUB_COMMIT_OPERATION
    assert success(outsider.get("/v1/effect-connectors"))["items"] == []
    with pytest.raises(ValueError, match="preview-only origin"):
        load_effect_connectors(accounts["settings"].effect_connectors, preview=False)
    target.mode = mode
    path = _approve(accounts)
    assert success(workload.post(path + "/execute"))["verification_state"] == outcome
    assert outsider.get(path + "/receipt").status_code == 404
    proof = _receipt(owner, path)
    assert proof["commit_oid"] == COMMIT and proof["observed_head_oid"] == target.head
    assert proof["approved_parent_oid"] == HEAD
    assert proof["approved_content_sha256"] == sha256(target.blob).hexdigest()
    assert proof["postcondition_matches"] == (mode == "lost")
    assert target.attempts == 1


def test_github_stale_expected_head_never_mutates(accounts):
    path = _approve(accounts, head="0" * 40)
    assert success(accounts["workload"].post(path + "/execute"))["verification_state"] == "CONFLICT"
    proof = _receipt(accounts["owner"], path)
    assert proof["mutation_attempted"] is False and accounts["target"].attempts == 0


def test_github_recovery_observes_delayed_commit_without_writer(accounts, monkeypatch):
    target = accounts["target"]
    target.mode = "pending"
    path = _approve(accounts)
    assert success(accounts["workload"].post(path + "/execute"))["state"] == "DISPATCHED"
    assert target.attempts == 1
    assert success(accounts["owner"].post(path + "/reconcile"))["state"] == "DISPATCHED"
    target.apply()
    monkeypatch.delenv(WRITER_ENV)
    assert success(accounts["owner"].post(path + "/reconcile"))["verification_state"] == "VERIFIED_SUCCESS"
    assert target.attempts == 1
