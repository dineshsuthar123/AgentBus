from copy import deepcopy
from typing import Any

import pytest

from scripts.pr_qualification import REPOSITORY_ID, WORKFLOW, matches, validate_marker

PR: dict[str,Any] = {
    "number": 17,
    "head": {"ref": "feature", "sha": "a" * 40, "repo": {"id": 123}},
    "base": {"sha": "b" * 40},
}
RUN = {
    "id": 5,
    "event": "pull_request",
    "repository": {"id": REPOSITORY_ID},
    "head_repository": {"id": 123},
    "path": WORKFLOW,
    "head_sha": PR["head"]["sha"],
    "head_branch": "feature",
    "pull_requests": [PR],
}
MERGE = "c" * 40


@pytest.mark.parametrize(
    "key,value",
    [
        ("head_sha", MERGE),
        ("head_repository", {"id": 5}),
        ("repository", {"id": 123}),
        ("event", "push"),
        ("pull_requests", []),
        ("path", "other"),
        ("head_branch", "main"),
        ("pull_requests", [dict(PR, number=19)]),
    ],
)
def test_aggregate_pr_identity(key, value):
    assert matches(RUN, WORKFLOW, PR)
    assert not matches({**RUN, key: value}, WORKFLOW, PR)


def test_aggregate_merge_identity():
    marker = {
        "name": "terminal-source-" + MERGE,
        "expired": False,
        "digest": "sha256:" + "e" * 64,
        "size_in_bytes": 100,
        "workflow_run": RUN,
    }
    validate_marker([marker], RUN, MERGE, WORKFLOW)
    for invalid in (
        [],
        [marker, marker],
        [dict(marker, expired=True)],
        [dict(marker, digest="")],
        [dict(marker, name="terminal-source-" + PR["head"]["sha"])],
        [dict(marker, workflow_run=dict(deepcopy(RUN), id=12))],
    ):
        with pytest.raises(ValueError):
            validate_marker(invalid, RUN, MERGE, WORKFLOW)
