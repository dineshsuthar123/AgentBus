"""Offline regression checks for the generated-diff path, with no paid execution."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agentbus.execution.models import FailureCategory
from agentbus.repo.test_detection import TestCommandDetector
from scripts.qualification import live_cases as live
from scripts.qualification import upstream
from scripts.qualification.azure_budget import digest, encode
from scripts.qualification.corpus import JS, PY, command


def test_case_contracts_are_distinct_bounded_and_explicit():
    assert set(live.CASES) == {
        "release-azure-calculator",
        "padding",
        "reject",
        "docs",
        "line-breaks",
        "refactor",
    }
    hashes = set()
    for name in live.CASES:
        case = live.contract(name)
        assert case["task"] and case["scope"] and case["oracle"]
        assert case["recipe"] and case["upstream"] and case["custody"]
        assert case["attempts"] == 1
        for limit in (
            "logical_tokens",
            "wire_bytes",
            "generation_tokens",
            "framing_tokens",
            "request_limit",
            "seconds",
        ):
            assert case[limit] > 0
        assert (case["expected"] == "EXPECTED_REJECTION") == (name == "reject")
        if name in {"docs", "line-breaks", "refactor"}:
            assert case["revision"] == JS[1] and upstream.LOCK in case["recipe"]
        elif name in {"padding", "reject"}:
            assert case["revision"] == PY[1]
        hashes.add(digest(encode(case)))
    assert len(hashes) == 6
    with pytest.raises(ValueError):
        live.contract("recovery")


def test_node_bridge_preserves_upstream_script(tmp_path, monkeypatch):
    project = tmp_path / "package.json"
    original = encode({"scripts": {"test": upstream.RECIPE}})
    project.write_bytes(original)
    monkeypatch.setattr(live.importlib.metadata, "version", lambda name: "9.2.0")
    live.configure_js(tmp_path, "docs")
    assert project.read_bytes() == original
    assert TestCommandDetector(str(tmp_path)).detect()["command"] == [
        "python",
        "-m",
        "pytest",
    ]
    body = (tmp_path / "test_syndra_oracle.py").read_text(encoding="utf-8")
    assert '["node", "syndra-oracle.mjs", "docs"]' in body
    assert "check=True" in body and "3368" in body
    with pytest.raises(FileExistsError):
        live.configure_js(tmp_path, "docs")


def fixture(root, path="index.js"):
    root.mkdir()
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(b"function first() {}\n")
    command(root, "git", "init", "-q")
    command(root, "git", "add", "--", path)
    command(
        root,
        "git",
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-qm",
        "baseline",
    )
    return file


def test_retained_js_submission_must_match_and_pass_upstream(tmp_path, monkeypatch):
    source = tmp_path / "runtime"
    baseline = tmp_path / "upstream"
    baseline.mkdir()
    candidate = fixture(source)
    original = candidate.read_bytes()
    (baseline / "index.js").write_bytes(original)
    submitted = b'function escaped() {return "\\\\u000a";}\n'
    candidate.write_bytes(submitted)
    patch = tmp_path / "candidate.diff"
    patch.write_bytes(command(source, "git", "diff", "--no-ext-diff", "HEAD").encode())
    seen = []

    def oracle(root, name):
        seen.append((name, (root / "index.js").read_bytes()))
        return 3367

    def run():
        return upstream.grade_generated(
            "line-breaks", baseline, source, patch, tmp_path
        )

    monkeypatch.setattr(
        upstream, "case", lambda *args: pytest.fail("scripted grading path")
    )
    monkeypatch.setattr(upstream, "independent_js", oracle)
    checks = {"exit": 0, "ava_three_passed": True}
    monkeypatch.setattr(upstream, "check", lambda *args: checks)
    assert run()["diff_sha256"] == digest(patch.read_bytes())
    assert seen == [("line-breaks", submitted)]
    (baseline / "index.js").write_bytes(original)
    checks["exit"] = 1
    with pytest.raises(ValueError, match="Incomplete upstream"):
        run()
    (baseline / "index.js").write_bytes(original)
    extra = source / "unexpected.js"
    extra.write_bytes(b"extra")
    with pytest.raises(ValueError, match="Retained diff mismatch"):
        run()
    extra.unlink()
    candidate.write_bytes(b"drift\n")
    with pytest.raises(ValueError, match="Retained diff mismatch"):
        run()


@pytest.mark.parametrize(
    "failure,decision,expected",
    [
        (FailureCategory.REVIEWER_REJECTION, False, True),
        (FailureCategory.REVIEWER_REJECTION, True, False),
        (FailureCategory.VERIFIER_FAILURE, False, False),
        (FailureCategory.REVIEWER_REJECTION, None, False),
    ],
)
def test_negative_control_requires_explicit_rejection(
    tmp_path, monkeypatch, failure, decision, expected
):
    attempt = SimpleNamespace(
        error_category=failure, metadata={"task_review": {"approved": decision}}
    )
    snapshot = SimpleNamespace(attempts=[attempt])
    store = SimpleNamespace(load_snapshot=lambda run: snapshot)
    monkeypatch.setattr(live, "StateStore", lambda path: store)
    source = SimpleNamespace(owned_root=tmp_path)
    result = {"run_id": "run", "outcome": "failed", "reviewer": False, "retries": 0}
    if expected:
        live.rejected(source, result)
        assert result["expected_rejection"] and result["reviewer"] is False
    else:
        with pytest.raises(ValueError):
            live.rejected(source, result)


def test_rejects_other_test_mutations(tmp_path):
    root = tmp_path / "root"
    path = live.contract("reject")["scope"][0]
    file = fixture(root, path)
    file.write_text("pass\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Unexpected rejection"):
        live.grade_rejection(root, tmp_path, 297, path, b"unexpected")
