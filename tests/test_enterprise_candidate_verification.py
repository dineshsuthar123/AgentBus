import json
import subprocess
from unittest.mock import patch

import pytest

from scripts import verify_enterprise_candidate as delivery


def test_required_workflow_names_expand_the_declared_jobs():
    definition = {"jobs": {
        "default": {},
        "matrix": {"name": "Build / ${{ matrix.platform }}", "strategy": {"matrix": {"platform": ["Linux", "Windows"]}}},
        "included": {"name": "${{ matrix.name }}", "strategy": {"matrix": {"include": [{"name": "Included profile"}]}}},
        "provenance": {"name": "Attest", "if": delivery.ENTERPRISE_PUSH_GUARD},
    }}
    assert delivery.expected_jobs(definition) == {"default", "Build / Linux", "Build / Windows", "Included profile", "Attest"}
    definition["jobs"]["default"]["if"] = "false"
    with pytest.raises(ValueError, match="Unsupported job condition"):
        delivery.expected_jobs(definition)


@pytest.mark.parametrize(("jobs", "reason"), [
    ([], "Missing"),
    ([{"name": "required", "status": "completed", "conclusion": "skipped"}], "Unsuccessful"),
    ([{"name": "unrelated", "status": "completed", "conclusion": "success"}], "Unexpected"),
])
def test_green_workflow_requires_every_declared_success(jobs, reason):
    sha = "a" * 40
    identity = {"path": delivery.WORKFLOW, "head_sha": sha, "head_branch": delivery.BRANCH, "event": "push",
                "repository": {"id": delivery.REPOSITORY_ID}, "head_repository": {"id": delivery.REPOSITORY_ID}}
    response = {"databaseId": 1, "headSha": sha, "headBranch": delivery.BRANCH, "event": "push",
                "status": "completed", "conclusion": "success", "jobs": jobs}
    with patch.object(delivery, "run_metadata", return_value=identity), patch.object(
        delivery, "github", return_value=json.dumps(response),
    ), pytest.raises(ValueError, match=reason):
        delivery.validate_run("1", sha, delivery.WORKFLOW, {"required"})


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
        delivery.verify("1", revision, tmp_path / "output")
    git("add", verifier.name)
    with pytest.raises(ValueError, match="clean index and tracked worktree"):
        delivery.require_exact_checkout(revision)
    git("restore", "--staged", verifier.name)
    git("update-index", "--assume-unchanged", verifier.name)
    with pytest.raises(ValueError, match="clean index and tracked worktree"):
        delivery.require_exact_checkout(revision)
