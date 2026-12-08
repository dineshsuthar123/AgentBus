import hashlib
import json
import subprocess
import sys
from unittest.mock import patch

import pytest

from scripts import verify_enterprise_candidate as delivery


def test_required_workflow_names_expand_the_declared_jobs():
    definition = {"jobs": {
        "default": {},
        "matrix": {"name": "Build / ${{ matrix.platform }}", "strategy": {"matrix": {"platform": ["Linux", "Windows"]}}},
        "included": {"name": "${{ matrix.name }}", "strategy": {"matrix": {"include": [{"name": "Included profile"}]}}},
        delivery.PROVENANCE_JOB: {"name": "Attest", "if": delivery.ENTERPRISE_PUSH_GUARD},
    }}
    assert delivery.expected_jobs(definition) == {"default", "Build / Linux", "Build / Windows", "Included profile", "Attest"}
    assert delivery.expected_jobs(definition, event="pull_request") == {
        "default", "Build / Linux", "Build / Windows", "Included profile",
    }
    for condition in ("false", False, delivery.ENTERPRISE_PUSH_GUARD):
        definition["jobs"]["default"]["if"] = condition
        with pytest.raises(ValueError, match="Unsupported job condition"):
            delivery.expected_jobs(definition, event="pull_request")


SHA = "a" * 40
SUCCESSFUL_JOB = {"name": "required", "status": "completed", "conclusion": "success", "databaseId": 42,
                  "url": "https://example.invalid/job"}


def run_origin(branch, *, run_id=1, path=delivery.WORKFLOW):
    return {"id": run_id, "path": path, "head_sha": SHA, "head_branch": branch, "event": "push",
            "repository": {"id": delivery.REPOSITORY_ID}, "head_repository": {"id": delivery.REPOSITORY_ID},
            "run_attempt": 1, "status": "completed", "conclusion": "success"}


def run_view(branch, jobs):
    return {"databaseId": 1, "headSha": SHA, "headBranch": branch, "event": "push", "url": "https://example.invalid/run",
            "status": "completed", "conclusion": "success", "jobs": jobs}


@pytest.mark.parametrize("branch", delivery.ALLOWED_BRANCHES)
def test_exact_push_run_accepts_the_selected_branch(branch, monkeypatch):
    monkeypatch.setattr(delivery, "run_metadata", lambda _: run_origin(branch))
    monkeypatch.setattr(delivery, "github", lambda *args: json.dumps(run_view(branch, [SUCCESSFUL_JOB])))
    run = delivery.validate_run("1", SHA, delivery.WORKFLOW, {"required"}, branch=branch)
    assert run["jobs"]["required"]["conclusion"] == "success"


@pytest.mark.parametrize(("jobs", "reason"), [
    ([], "Missing: \\['required'\\]"),
    ([{**SUCCESSFUL_JOB, "conclusion": "skipped"}], "Unsuccessful: \\['required'\\]"),
    ([{**SUCCESSFUL_JOB, "conclusion": "failure"}], "Unsuccessful: \\['required'\\]"),
    ([{**SUCCESSFUL_JOB, "name": "unrelated"}], "Unexpected: \\['unrelated'\\]"),
    ([SUCCESSFUL_JOB, SUCCESSFUL_JOB], "Duplicate names: True"),
])
def test_green_workflow_requires_every_declared_success(jobs, reason):
    identity = run_origin("main")
    response = run_view("main", jobs)
    with patch.object(delivery, "run_metadata", return_value=identity), patch.object(
        delivery, "github", return_value=json.dumps(response),
    ), pytest.raises(ValueError, match=reason):
        delivery.validate_run("1", SHA, delivery.WORKFLOW, {"required"}, branch="main")


def test_pr_inventory_only_tolerates_the_declared_push_job_skip():
    provenance = {**SUCCESSFUL_JOB, "name": "Enterprise Artifact Provenance", "conclusion": "skipped"}
    skipped = frozenset({provenance["name"]})
    delivery.validate_job_inventory([SUCCESSFUL_JOB, provenance], {"required"}, skipped=skipped)
    with pytest.raises(ValueError, match="Unsuccessful: \\['required'\\]"):
        delivery.validate_job_inventory([{**SUCCESSFUL_JOB, "conclusion": "skipped"}, provenance],
                                       {"required"}, skipped=skipped)


@pytest.mark.parametrize(("field", "value"), [
    ("head_branch", delivery.ENTERPRISE_BRANCH),
    ("head_sha", "b" * 40),
    ("repository", {"id": 1}),
    ("head_repository", {"id": 1}),
    ("path", delivery.ENTERPRISE_WORKFLOW),
    ("event", "pull_request"),
    ("id", 2),
])
def test_run_origin_rejects_the_wrong_identity_even_if_other_fields_match(field, value, monkeypatch):
    monkeypatch.setattr(delivery, "run_metadata", lambda _: {**run_origin("main"), field: value})
    with pytest.raises(ValueError, match="exact source binding"):
        delivery.validate_run("1", SHA, delivery.WORKFLOW, {"required"}, branch="main")


def test_run_view_cannot_change_a_validated_run_to_another_branch(monkeypatch):
    monkeypatch.setattr(delivery, "run_metadata", lambda _: run_origin(delivery.ENTERPRISE_BRANCH))
    monkeypatch.setattr(delivery, "github", lambda *args: json.dumps(run_view("main", [SUCCESSFUL_JOB])))
    with pytest.raises(ValueError, match="exact source"):
        delivery.validate_run("1", SHA, delivery.WORKFLOW, {"required"}, branch=delivery.ENTERPRISE_BRANCH)


@pytest.mark.parametrize("branch", delivery.ALLOWED_BRANCHES)
def test_discovery_uses_the_selected_branch_and_rejects_mixed_push_runs(branch, monkeypatch):
    origins = {"1": run_origin(branch), "2": run_origin(branch, run_id=2, path=delivery.ENTERPRISE_WORKFLOW)}

    def github(*args):
        assert args[:2] == ("run", "list")
        assert args[args.index("--branch") + 1] == branch
        assert args[args.index("--commit") + 1] == SHA
        assert args[args.index("--event") + 1] == "push"
        return json.dumps([{"databaseId": 1}, {"databaseId": 2}])

    monkeypatch.setattr(delivery, "github", github)
    monkeypatch.setattr(delivery, "run_metadata", origins.__getitem__)
    assert delivery.resolve_runs(SHA, {}, 0, branch=branch) == {
        delivery.WORKFLOW: "1", delivery.ENTERPRISE_WORKFLOW: "2",
    }
    origins["2"]["head_branch"] = next(candidate for candidate in delivery.ALLOWED_BRANCHES if candidate != branch)
    with pytest.raises(ValueError, match="exact source binding"):
        delivery.resolve_runs(SHA, {}, 0, branch=branch)
    with pytest.raises(ValueError, match="exact source binding"):
        delivery.resolve_runs(SHA, {delivery.WORKFLOW: "1", delivery.ENTERPRISE_WORKFLOW: "2"}, 0, branch=branch)


@pytest.mark.parametrize("branch", delivery.ALLOWED_BRANCHES)
def test_artifact_metadata_cannot_cross_branches(branch, monkeypatch):
    metadata = {"id": 1, "head_sha": SHA, "head_branch": branch, "repository_id": delivery.REPOSITORY_ID,
                "head_repository_id": delivery.REPOSITORY_ID}
    artifact = {"name": "required", "id": 501, "digest": "sha256:" + "0" * 64, "size_in_bytes": 20, "expired": False,
                "archive_download_url": "https://example.invalid/artifact", "workflow_run": metadata}
    monkeypatch.setattr(delivery, "github", lambda *args: json.dumps({"artifacts": [artifact]}))
    assert delivery.artifact_inventory("1", SHA, {"required"}, branch=branch)["required"]["id"] == 501
    for field, wrong in (("head_branch", next(b for b in delivery.ALLOWED_BRANCHES if b != branch)),
                         ("head_sha", "b" * 40), ("id", 2), ("repository_id", 1), ("head_repository_id", 1)):
        correct = metadata[field]
        metadata[field] = wrong
        with pytest.raises(ValueError, match="Unexpected artifact source"):
            delivery.artifact_inventory("1", SHA, {"required"}, branch=branch)
        metadata[field] = correct


@pytest.mark.parametrize("branch", delivery.ALLOWED_BRANCHES)
def test_attestation_and_source_manifest_pin_the_same_branch(branch, monkeypatch, tmp_path):
    names = ("python/syndra-0.1.whl", "python/syndra-0.1.tar.gz", "python/python-build-inputs.txt",
             "editor/syndra-vscode.vsix", "editor/vsix-build-inputs.txt", "SOURCE")
    for name in names:
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(name.encode())

    def manifest(source_branch):
        ref = delivery.branch_ref(source_branch)
        (tmp_path / "SOURCE").write_text(
            f"repository={delivery.REPOSITORY}\nref={ref}\ncommit={SHA}\n"
            f"workflow={delivery.REPOSITORY}/{delivery.WORKFLOW}@{ref}\nrun=1\n", encoding="utf-8",
        )
        (tmp_path / "SHA256SUMS").write_text("".join(
            f"{hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()}  {name}\n" for name in names
        ), encoding="utf-8")

    calls = []

    def attest(*args):
        calls.append(args)
        assert args[:2] == ("attestation", "verify")
        assert args[args.index("--source-ref") + 1] == delivery.branch_ref(branch)
        assert args[args.index("--source-digest") + 1] == SHA
        assert args[args.index("--signer-workflow") + 1] == delivery.REPOSITORY + "/" + delivery.WORKFLOW
        assert "--deny-self-hosted-runners" in args

    monkeypatch.setattr(delivery, "github", attest)
    manifest(branch)
    wheel, digests = delivery.verify_distribution("1", SHA, tmp_path, branch=branch)
    assert wheel.name == "syndra-0.1.whl" and digests.keys() == set(names) and len(calls) == 7
    manifest(next(candidate for candidate in delivery.ALLOWED_BRANCHES if candidate != branch))
    with pytest.raises(ValueError, match="attested source manifest"):
        delivery.verify_distribution("1", SHA, tmp_path, branch=branch)


@pytest.mark.parametrize("option", [[], ["--branch", "refs/heads/main"], ["--branch", "release"]])
def test_cli_requires_an_allowed_branch(option, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["verify", "--commit", SHA, "--output", "verification", *option])
    with pytest.raises(SystemExit) as error:
        delivery.main()
    assert error.value.code == 2


def test_exact_source_rejects_modified_tracked_verifier_and_allows_untracked_evidence(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.check_output(("git", *args), cwd=tmp_path, text=True).strip()

    git("init")
    verifier = tmp_path / "verify_enterprise_candidate.py"
    verifier.write_text("# reviewed verification code\n", encoding="utf-8")
    git("add", verifier.name)
    git("-c", "user.name=Fixture", "-c", "user.email=git-fixture@example.invalid", "commit", "-m", "Fixture")
    revision = git("rev-parse", "HEAD")
    monkeypatch.setattr(delivery, "ROOT", tmp_path)
    (tmp_path / "untracked-evidence.json").write_text("{}", encoding="utf-8")
    delivery.require_exact_checkout(revision)

    verifier.write_text("# working copy differs\n", encoding="utf-8")
    with pytest.raises(ValueError, match="clean index and tracked worktree"):
        delivery.verify("1", revision, tmp_path / "output", branch="main")
    git("add", verifier.name)
    with pytest.raises(ValueError, match="clean index and tracked worktree"):
        delivery.require_exact_checkout(revision)
    git("restore", "--staged", verifier.name)
    git("update-index", "--assume-unchanged", verifier.name)
    with pytest.raises(ValueError, match="clean index and tracked worktree"):
        delivery.require_exact_checkout(revision)
