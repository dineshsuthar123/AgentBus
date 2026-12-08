from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
import json
import os
from pathlib import Path
from shutil import which
import subprocess
import sys
from threading import Barrier

import pytest

from agentbus.enterprise.app import create_app
from agentbus.enterprise.audit import digest_json
from agentbus.enterprise.effects import GIT_REF_OPERATION, INVOICE_OPERATION, load_effect_connectors
from agentbus.enterprise.git_effect import GitTargetWrite
from agentbus.enterprise.git_effect_target import GitRefTarget, create_app as create_target
from test_control_plane import action, add_agent, add_member, client, network_app, psycopg, success, tenants  # noqa: F401


WRITER_ENV = "SYNDRA_EFFECT_GIT_FIXTURE_WRITER"
OBSERVER_ENV = "SYNDRA_EFFECT_GIT_FIXTURE_OBSERVER"
WRITER = "disposable-git-writer-fixture-01"
OBSERVER = "disposable-git-observer-fixture-01"


@pytest.fixture
def owned_git(tmp_path):
    git = which("git")
    if not git:
        pytest.skip("Git is unavailable")
    repository = tmp_path.resolve() / "owned.git"
    initialized = subprocess.run((git, "init", "--quiet", "--bare", "--object-format=sha256",
                                  "--ref-format=reftable", str(repository)), capture_output=True, check=False)
    if initialized.returncode:
        pytest.skip("The local Git does not support SHA-256 and reftable repositories")

    def command(*args):
        return subprocess.run(
            (git, "--git-dir", str(repository), "-c", "user.name=Owned fixture",
             "-c", "user.email=owned@example.invalid", *args),
            input="", capture_output=True, check=True, text=True, timeout=5,
        ).stdout.strip()

    tree = command("mktree")
    old = command("commit-tree", tree, "-m", "old")
    new = command("commit-tree", tree, "-p", old, "-m", "new")
    diverged = command("commit-tree", tree, "-m", "unrelated")
    command("update-ref", "refs/heads/main", old)

    def target():
        return GitRefTarget(repository=repository, repository_id="owned-git", branches=("main",), git=Path(git))

    return target, command, old, new, diverged


def test_reftable_marker_and_ref_cas_survive_restart_and_duplicate_delivery(owned_git):
    new_target, git, old, new, wrong = owned_git
    target = new_target()
    fields = {"repository_id": "owned-git", "expected_old_oid": old, "new_oid": new}
    bad = GitTargetWrite(**{**fields, "new_oid": wrong}, operation_id="1" * 32)
    assert not target.mutate("main", bad)
    assert target.observe(bad.operation_id) is None
    assert git("show-ref", "--hash", "refs/heads/main") == old

    write = GitTargetWrite(**fields, operation_id="2" * 32)
    assert target.mutate("main", write)
    assert git("show-ref", "--hash", "refs/heads/main") == new
    conflict = GitTargetWrite(**fields, operation_id="3" * 32)
    assert target.mutate("main", conflict)
    assert target.observe(conflict.operation_id).record.result == "conflict"

    # An operator force-reset lets the original CAS predicate hold again. The
    # already-present operation marker must prevent a second branch mutation.
    git("update-ref", "refs/heads/main", old, new)
    replacement = new_target()
    original = replacement.observe(write.operation_id)
    assert original.record.result == "applied" and original.observed_commit_oid == new
    assert not replacement.mutate("main", write)
    assert git("show-ref", "--hash", "refs/heads/main") == old
    assert replacement.observe(write.operation_id) == original


def test_racing_git_writers_cannot_both_advance_the_old_commit(owned_git):
    new_target, git, old, new, _ = owned_git
    alternate = git("commit-tree", git("mktree"), "-p", old, "-m", "competing")
    target = new_target()
    barrier = Barrier(2)
    run = target._run

    def meet_on_cas(*args, **kwargs):
        if args[0] == "update-ref":
            barrier.wait(timeout=4)
        return run(*args, **kwargs)

    target._run = meet_on_cas
    writes = [GitTargetWrite(repository_id="owned-git", expected_old_oid=old, new_oid=oid, operation_id=key * 32)
              for oid, key in [(new, "a"), (alternate, "b")]]
    with ThreadPoolExecutor(max_workers=2) as threads:
        outcomes = list(threads.map(lambda write: target.mutate("main", write), writes))
    assert outcomes.count(True) == 1
    winner, loser = [writes[outcomes.index(value)] for value in (True, False)]
    assert new_target().observe(winner.operation_id).observed_commit_oid == winner.new_oid
    assert new_target().observe(loser.operation_id) is None
    assert git("show-ref", "--hash", "refs/heads/main") == winner.new_oid


@pytest.fixture
def git_accounts(owned_git, tenants, tmp_path, monkeypatch):
    new_target, git, old, new, _ = owned_git
    peer = create_target(new_target(), WRITER, OBSERVER)
    (alpha, beta), raw_settings = tenants
    monkeypatch.setenv(WRITER_ENV, WRITER)
    monkeypatch.setenv(OBSERVER_ENV, OBSERVER)
    with ExitStack() as stack:
        peer_url = stack.enter_context(network_app(peer))
        catalog = tmp_path / "git-effects.json"
        catalog.write_text(json.dumps([{
            "kind": "git_ref", "tenant": alpha["tenant_id"], "name": "local-git", "revision": "1",
            "origin": peer_url, "repository_id": "owned-git", "branches": ["main"],
            "writer_credential_env": WRITER_ENV, "observer_credential_env": OBSERVER_ENV,
        }]), encoding="utf-8")
        settings = replace(raw_settings, effect_connectors=str(catalog))
        base = stack.enter_context(network_app(settings))
        owner = stack.enter_context(client(base, alpha["credential"]["token"]))
        other = stack.enter_context(client(base, beta["credential"]["token"]))
        reviewer = stack.enter_context(client(base, add_member(owner, "git-reviewer", "approver")))
        security = stack.enter_context(client(base, add_member(owner, "git-security", "security_admin")))
        agent, key = add_agent(owner, GIT_REF_OPERATION, INVOICE_OPERATION)
        operator = stack.enter_context(client(base, key["token"]))
        success(owner.post("/v1/policies", json={"rules": [{
            "name": "Review a Git branch advance", "operation": GIT_REF_OPERATION,
            "effect": "REQUIRE_APPROVAL", "approval_stages": [{"role": "approver"}, {"role": "security_admin"}],
        }]}), 201)
        yield {
            "git": git, "old": old, "new": new, "peer": peer_url, "target": new_target,
            "settings": settings, "owner": owner, "owner_token": alpha["credential"]["token"], "other": other,
            "reviewer": reviewer, "security": security, "agent": agent, "operator": operator, "token": key["token"],
            "tenant": alpha["tenant_id"],
        }


def _submit(accounts, key):
    return action(
        accounts["agent"], GIT_REF_OPERATION, key, resource="git-ref:local-git:main",
        arguments={"expected_old_oid": accounts["old"], "new_oid": accounts["new"]},
    )


def _approve(accounts, action_url):
    request = {"decision": "approve"}
    assert success(accounts["reviewer"].post(action_url + "/approvals", json=request))["state"] == "PENDING_APPROVAL"
    assert success(accounts["security"].post(action_url + "/approvals", json=request))["state"] == "READY"


def test_git_policy_requires_exact_approval_and_independent_receipt(git_accounts):
    accounts = git_accounts
    operator, owner, outsider = accounts["operator"], accounts["owner"], accounts["other"]
    descriptor = success(owner.get("/v1/effect-connectors"))["items"][0]
    assert descriptor["operation"] == GIT_REF_OPERATION
    assert success(outsider.get("/v1/effect-connectors"))["items"] == []
    with pytest.raises(ValueError, match="preview-only origin"):
        load_effect_connectors(accounts["settings"].effect_connectors, preview=False)

    wrong_operation = {**_submit(accounts, "git-wrong-op"), "operation": INVOICE_OPERATION}
    assert operator.post("/v1/actions/submit", json=wrong_operation).status_code == 404
    wrong_kind = {**_submit(accounts, "git-wrong-kind"), "resource": "invoice:local-git:main"}
    assert operator.post("/v1/actions/submit", json=wrong_kind).status_code == 404
    unreviewed = {**_submit(accounts, "git-unreviewed"), "resource": "git-ref:local-git:other"}
    assert operator.post("/v1/actions/submit", json=unreviewed).status_code == 422

    submitted = success(operator.post("/v1/actions/submit", json=_submit(accounts, "git-first")))
    path = f"/v1/actions/{submitted['id']}"
    assert submitted["state"] == "PENDING_APPROVAL"
    assert operator.post(path + "/execute").status_code == 409
    assert accounts["git"]("show-ref", "--hash", "refs/heads/main") == accounts["old"]
    _approve(accounts, path)

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = list(pool.map(lambda _: operator.post(path + "/execute"), range(2)))
    assert sorted(response.status_code for response in attempts) == [200, 409]
    assert next(item for item in attempts if item.is_success).json()["verification_state"] == "VERIFIED_SUCCESS"
    assert outsider.get(path + "/receipt").status_code == 404
    receipt = success(owner.get(path + "/receipt"))
    evidence = receipt["receipt"]["observation"]
    operation_id = evidence["operation_id"]
    assert receipt["sha256"] == digest_json(receipt["receipt"])
    assert evidence["source"] == "git.reftable.operation_marker"
    assert evidence["observed_oid"] == accounts["new"]
    assert accounts["git"]("show-ref", "--hash", "refs/heads/main") == accounts["new"]
    assert accounts["git"]("show-ref", "--hash", f"refs/syndra/effects/{operation_id}/record") == evidence["marker_oid"]
    assert accounts["git"]("show-ref", "--hash", f"refs/syndra/effects/{operation_id}/commit") == accounts["new"]
    assert all(key not in json.dumps(receipt) for key in (WRITER, OBSERVER))

    operation_url = f"/v1/git/operations/{operation_id}"
    with client(accounts["peer"], WRITER) as writer, client(accounts["peer"], OBSERVER) as reader:
        assert writer.get(operation_url).status_code == 401
        assert reader.patch("/v1/git/refs/main", json={}).status_code == 401
        assert success(reader.get(operation_url))["record"]["result"] == "applied"

    stale = success(operator.post("/v1/actions/submit", json=_submit(accounts, "git-stale")))
    stale_url = f"/v1/actions/{stale['id']}"
    _approve(accounts, stale_url)
    assert success(operator.post(stale_url + "/execute"))["verification_state"] == "CONFLICT"


def test_replacement_control_plane_recovers_from_writer_exit_after_git_commit(git_accounts, monkeypatch):
    accounts = git_accounts
    submitted = success(accounts["operator"].post("/v1/actions/submit", json=_submit(accounts, "git-writer-exit")))
    action_id = submitted["id"]
    path = f"/v1/actions/{action_id}"
    _approve(accounts, path)
    script = """
import os
from agentbus.enterprise.app import create_app
from agentbus.enterprise.config import Settings
from agentbus.enterprise.git_effect import GitRefConnector

class Crash(GitRefConnector):
    def dispatch(self, probe):
        super().dispatch(probe)
        os._exit(73)

app = create_app(Settings(os.environ["SYNDRA_ENTERPRISE_TEST_DSN"], preview=True,
                          effect_connectors=os.environ["GIT_FIXTURE_CATALOG"]))
app.state.db.open()
key, connector = next(iter(app.state.actions.effect_connectors.items()))
app.state.actions.effect_connectors[key] = Crash.model_validate(connector.model_dump())
principal = app.state.auth.identify(os.environ["GIT_FIXTURE_TOKEN"])
app.state.actions.execute(principal, os.environ["GIT_FIXTURE_ACTION"])
"""
    result = subprocess.run(
        (sys.executable, "-c", script), check=False, timeout=20,
        cwd=Path(__file__).resolve().parents[2],
        env={**os.environ, "GIT_FIXTURE_CATALOG": accounts["settings"].effect_connectors,
             "GIT_FIXTURE_TOKEN": accounts["token"], "GIT_FIXTURE_ACTION": action_id},
        capture_output=True, text=True,
    )
    assert result.returncode == 73, result.stderr
    unsettled = success(accounts["owner"].get(path))
    operation_id = unsettled["effect"]["operation_id"]
    assert unsettled["state"] == "DISPATCHED"
    assert accounts["git"]("show-ref", "--hash", "refs/heads/main") == accounts["new"]
    assert accounts["target"]().observe(operation_id).record.result == "applied"

    monkeypatch.delenv(WRITER_ENV)
    with psycopg.connect(os.environ["SYNDRA_ENTERPRISE_TEST_ADMIN_DSN"]) as database:
        database.execute(
            """UPDATE syndra_enterprise.action_reconciliation_outbox
               SET verification_lease_until = clock_timestamp() - interval '1 second'
               WHERE tenant_id = %s AND action_id = %s""", (accounts["tenant"], action_id),
        )
    with network_app(accounts["settings"]) as endpoint, client(endpoint, accounts["owner_token"]) as owner:
        assert success(owner.post(path + "/reconcile"))["verification_state"] == "VERIFIED_SUCCESS"
        receipt = success(owner.get(path + "/receipt"))
        assert receipt["receipt"]["observation"]["operation_id"] == operation_id
    assert accounts["git"]("show-ref", "--hash", "refs/heads/main") == accounts["new"]
