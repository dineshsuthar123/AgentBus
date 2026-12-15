"""Fail-closed, read-only qualification of both pull_request workflow runs."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from .verify_enterprise_candidate import (
    ENTERPRISE_WORKFLOW,
    REPOSITORY,
    REPOSITORY_ID,
    WORKFLOW,
    git,
    github,
    validate_job_inventory,
    workflow_inventory,
)

MARKERS = {WORKFLOW: "terminal-source-", ENTERPRISE_WORKFLOW: "enterprise-preview-"}


def api(path: str):
    return json.loads(github("api", f"repos/{REPOSITORY}/{path}"))


def matches(run, path, pr):
    return (
        run["event"] == "pull_request"
        and run["path"] == path
        and run["repository"]["id"] == REPOSITORY_ID
        and run["head_repository"]["id"] == pr["head"]["repo"]["id"]
        and run["head_sha"] == pr["head"]["sha"]
        and run["head_branch"] == pr["head"]["ref"]
        and (
            any(
                p["number"] == pr["number"] and p["base"]["sha"] == pr["base"]["sha"]
                for p in run["pull_requests"]
            )
        )
    )


def validate_marker(artifacts, run, merge, path):
    markers = [a for a in artifacts if a["name"].startswith(MARKERS[path])]
    if len(markers) != 1:
        raise ValueError("Missing or duplicate merge identity")
    marker = markers[0]
    if (
        marker["name"] != MARKERS[path] + merge
        or not re.fullmatch("sha256:[0-9a-f]{64}", marker["digest"])
        or marker["expired"]
        or marker["size_in_bytes"] <= 0
        or marker["workflow_run"]["id"] != run["id"]
        or marker["workflow_run"]["head_sha"] != run["head_sha"]
    ):
        raise ValueError("Wrong merge artifact identity")
    print("Merge marker", marker["name"], marker["digest"])


def verify_suite(run, suite, jobs):
    """Bind job inventory to the Actions app, suite and this exact attempt."""
    if (
        suite["id"] != run["check_suite_id"]
        or suite["app"]["id"] != 15368
        or suite["head_sha"] != run["head_sha"]
        or any(
            j["run_id"] != run["id"]
            or j["head_sha"] != run["head_sha"]
            or j["run_attempt"] != run["run_attempt"]
            for j in jobs
        )
    ):
        raise ValueError("Untrusted Actions suite or mixed run attempts")


def qualify(path, pr, merge):
    sha = pr["head"]["sha"]
    data = api(
        f"actions/workflows/{Path(path).name}/runs?event=pull_request&head_sha={sha}&per_page=100"
    )
    candidates = [r for r in data["workflow_runs"] if matches(r, path, pr)]
    if not candidates:
        return False
    run = max(candidates, key=lambda r: r["id"])
    if run["status"] != "completed":
        return False
    if run["conclusion"] != "success":
        raise ValueError(f"{run['html_url']} concluded {run['conclusion']}")
    base = f"actions/runs/{run['id']}"
    jobs = api(f"{base}/jobs?per_page=100&filter=latest")
    if len(jobs["jobs"]) != jobs["total_count"]:
        raise ValueError("Incomplete job inventory")
    verify_suite(run, api(f"check-suites/{run['check_suite_id']}"), jobs["jobs"])
    required = workflow_inventory(merge, path, event="pull_request")
    excluded = workflow_inventory(merge, path, event="push") - required
    validate_job_inventory(jobs["jobs"], required, skipped=frozenset(excluded))
    artifacts = api(f"{base}/artifacts?per_page=100")
    if len(artifacts["artifacts"]) != artifacts["total_count"]:
        raise ValueError("Incomplete artifact inventory")
    validate_marker(artifacts["artifacts"], run, merge, path)
    for number in range(1, run["run_attempt"]):
        previous = api(f"{base}/attempts/{number}")
        print(
            "Prior attempt requires diagnosis",
            previous["html_url"],
            number,
            previous["conclusion"],
        )
    print(
        run["html_url"],
        "attempt",
        run["run_attempt"],
        len(required),
        "passed",
        sorted(excluded),
        "push only",
        flush=True,
    )
    return True


def main():
    pr = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))[
        "pull_request"
    ]
    merge = os.environ["GITHUB_SHA"]
    if git("rev-parse", "HEAD") != merge or pr["base"]["repo"]["id"] != REPOSITORY_ID:
        raise ValueError("Wrong checkout or repository")
    parents = [
        line[7:]
        for line in git("cat-file", "-p", merge).split("\n\n", 1)[0].splitlines()
        if line.startswith("parent ")
    ]
    if parents != [pr["base"]["sha"], pr["head"]["sha"]]:
        raise ValueError("Merge ancestry differs from the pull request")
    deadline = time.monotonic() + 90 * 60
    while time.monotonic() < deadline:
        results = [qualify(path, pr, merge) for path in MARKERS]
        if all(results):
            latest = api(f"pulls/{pr['number']}")
            if (
                latest["head"]["sha"],
                latest["base"]["sha"],
                latest["merge_commit_sha"],
            ) != (pr["head"]["sha"], pr["base"]["sha"], merge):
                raise ValueError("Pull request changed since checkout")
            print("Qualified", pr["head"]["sha"], "on", merge)
            return
        time.sleep(45)
    raise TimeoutError("Incomplete PR qualification")


if __name__ == "__main__":
    main()
