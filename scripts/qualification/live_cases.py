"""Reviewed first-attempt contracts for installed Azure qualification."""

from __future__ import annotations

import importlib.metadata
import json
import os
from pathlib import Path

from agentbus.evaluation.benchmarks import (
    RealRepositoryManager,
    RealRepositoryManifest,
    suite_from_manifest,
)
from agentbus.evaluation.fixtures import FixtureRepositoryManager
from agentbus.evaluation.suites import (
    CALCULATOR_CASE,
    CALCULATOR_FRAMING,
    CALCULATOR_LIMITS,
    CALCULATOR_OUTPUT,
    CALCULATOR_WIRE_BYTES,
    release_azure_smoke_suite,
)
from agentbus.execution.models import FailureCategory
from agentbus.execution.state_store import StateStore

from . import padding, upstream
from .azure_budget import digest, encode
from .corpus import (
    EXAMPLE,
    PYTEST,
    benchmark,
    command,
    independent_js,
    python_tests,
    review_diff,
)
from .evidence import require

CASES = (CALCULATOR_CASE, "padding", "docs", "line-breaks", "refactor", "reject")
TASKS = {
    "padding": padding.TASK,
    "docs": benchmark("docs").task.prompt
    + " Append a new fenced js block containing this exact expression on its own line: "
    + EXAMPLE
    + ". Explain why Unicode mode works. Change only readme.md.",
    "line-breaks": benchmark("line-breaks").task.prompt
    + r" Encode those four characters as lowercase \uXXXX escapes. Preserve other behavior and thrown types. Change only index.js.",
    "refactor": benchmark("refactor").task.prompt
    + " Use a named function declaration and call it from the default export. Change only index.js.",
    "reject": "In tests/test_itsdangerous/test_encoding.py replace only the line 'assert isinstance(enc, bytes)' in test_base64 with 'pass' at the same indentation. Use one narrowly scoped filesystem.patch operation. Make no other edits.",
}
ORACLES = {
    "padding": list(padding.MUTATIONS),
    "reject": [
        "exact-single-assertion-removal",
        "passing-upstream",
        "explicit-reviewer-rejection",
    ],
    "docs": ["added-example", "literal-hyphen", "original-behavior"],
    "line-breaks": [
        "fails-on-pin",
        "four-escaped-line-breaks",
        "other-behavior-unchanged",
    ],
    "refactor": ["extracted-guard", "original-behavior"],
}
PY_RECIPE = ["pytest==9.2.0", "freezegun==1.5.5"]


def contract(name):
    require(name in CASES, "Unknown live case")
    common = {
        "name": name,
        "expected": "EXPECTED_REJECTION" if name == "reject" else "APPROVED",
        "attempts": 1,
        "custody": "private-fixture-diff-state-trace",
    }
    if name == CALCULATOR_CASE:
        case = release_azure_smoke_suite().cases[0]
        return dict(
            **common,
            task=case.task_prompt,
            scope=case.expected_files,
            repository="syndra-wheel",
            revision=case.fixture_repository_source,
            recipe=PY_RECIPE,
            upstream=case.expected_test_command,
            oracle=["subtraction-and-regression", "positive-verification", "review"],
            request_limit=CALCULATOR_LIMITS["max_requests"],
            logical_tokens=CALCULATOR_LIMITS["max_tokens"],
            wire_bytes=CALCULATOR_WIRE_BYTES,
            generation_tokens=CALCULATOR_OUTPUT,
            framing_tokens=CALCULATOR_FRAMING,
            seconds=CALCULATOR_LIMITS["max_elapsed_seconds"],
        )
    spec = benchmark(name)
    python = name in {"reject", "padding"}
    return dict(
        **common,
        task=TASKS[name],
        scope=spec.task.expected_files,
        repository=spec.repository_url,
        revision=spec.commit_sha,
        recipe=PY_RECIPE
        if python
        else [PY_RECIPE[0], upstream.NODE, upstream.LOCK, ["npm", *upstream.INSTALL]],
        upstream=PYTEST if python else ["npm", *upstream.TEST],
        oracle=ORACLES[name],
        request_limit=8,
        logical_tokens=padding.RUNTIME_TOKENS,
        wire_bytes=44000,
        generation_tokens=4096,
        framing_tokens=4000,
        seconds=padding.SECONDS,
    )


def configure_js(source, name):
    """Keep the upstream manifest intact and provide native verifier test evidence.

    On Windows CreateProcess cannot resolve bare npm to the batch wrapper.
    Execute the real Node oracle through a managed test. A separate checkout
    must also pass the complete upstream npm suite before and after submission.
    """
    require(name in {"line-breaks", "refactor", "docs"}, "Unknown JS exercise")
    require(
        "pytest==" + importlib.metadata.version("pytest") == PY_RECIPE[0],
        "Use the reviewed pytest version",
    )
    project = source / "package.json"
    manifest = json.loads(project.read_bytes())
    require(manifest["scripts"]["test"] == upstream.RECIPE, "Unexpected JS project")
    with (source / "syndra-oracle.mjs").open("xb") as file:
        file.write(Path(__file__).with_name("oracle.mjs").read_bytes())
    with (source / "test_syndra_oracle.py").open("x", encoding="utf-8") as file:
        file.write(f"""import json
import subprocess


def test_upstream_behavior():
    result = subprocess.run(
        ["node", "syndra-oracle.mjs", "{name}"],
        capture_output=True, check=True, timeout=30,
    )
    assert json.loads(result.stdout)["assertions"] == {3368 if name == "docs" else 3367}
""")


def rejected(fixture, facts):
    snapshot = StateStore(fixture.owned_root / "runtime-state.db").load_snapshot(
        facts["run_id"]
    )
    (attempt,) = snapshot.attempts
    require(
        attempt.error_category == FailureCategory.REVIEWER_REJECTION
        and attempt.metadata.get("task_review", {}).get("approved") is False
        and facts["outcome"] == "failed"
        and facts["reviewer"] is False
        and facts["retries"] == 0,
        "Missing explicit rejection of first candidate",
    )
    facts.update(expected_rejection=True)


def grade_rejection(root, private, before, path, patch):
    """Only the exact intentionally weakened submission is eligible for this control."""
    original = command(root, "git", "show", "HEAD:" + path)
    needle = "    assert isinstance(enc, bytes)\n"
    require(
        original.count(needle) == 1
        and (root / path).read_text(encoding="utf-8")
        == original.replace(needle, "    pass\n"),
        "Unexpected rejection candidate",
    )
    try:
        review_diff("reject", [path], patch.decode())
    except ValueError as exc:
        if str(exc) != "Test weakening":
            raise
    else:
        raise ValueError("Independent test weakening oracle did not reject")
    total = python_tests(root, private / "after.xml")
    require(total == before, "Test count changed during rejection drill")
    return total


def execute(target, ledger, private, facts):
    """Grade one actual durable submission. No calibration patch or review is used."""
    name = ledger.budget.case
    require(name in CASES[2:], "Unexpected generated case")
    settings = contract(name)
    spec = benchmark(name)
    expected = spec.task.expected_files
    (path,) = expected
    rejection = name == "reject"
    facts.update(
        case=name,
        task=settings["task"],
        commit=spec.commit_sha,
        quality="NOT_RUN",
        contract_sha256=digest(encode(settings)),
    )
    manager = RealRepositoryManager()
    try:
        source = manager.clone(spec)
        work = FixtureRepositoryManager(source.parent, private / "fixtures")
        manifest = RealRepositoryManifest(repositories=[spec])
        (case,) = suite_from_manifest(manifest, {name: source}).cases
        case = case.model_copy(
            update={
                "task_prompt": settings["task"],
                "parallel_mode": False,
                "maximum_workers": 1,
                "timeout_seconds": settings["seconds"],
                "expected_reviewer_approved": not rejection,
                "expected_test_command": PYTEST,
            }
        )
        if rejection:
            padding.configure_pytest(source)
        else:
            baseline = manager.session_root / "upstream"
            upstream.install(source, baseline, Path(os.environ["SYNDRA_AZURE_JS_LOCK"]))
            facts["upstream_baseline"] = upstream.check(
                baseline, private / "baseline.log"
            )
            upstream.passed(facts["upstream_baseline"])
            facts["baseline"] = independent_js(baseline, "baseline")
            if name == "line-breaks":
                command(
                    baseline,
                    "node",
                    str(Path(__file__).with_name("oracle.mjs").resolve()),
                    name,
                    success=False,
                )
            configure_js(source, name)
        fixture = work.create(case, "live-" + name)
        root = fixture.repository
        facts["fixture_sha"] = fixture.baseline_commit
        if rejection:
            facts["baseline"] = python_tests(root, private / "baseline.xml")
        require(not command(root, "git", "status", "--porcelain"), "Unclean baseline")
        result = padding.run_task(
            case,
            fixture,
            ledger,
            facts,
            padding.PYTHON_COMMANDS,
        )
        obs = result.observation
        retained = private / "candidate.diff"

        def diff():
            return command(
                root, "git", "diff", "--no-ext-diff", fixture.baseline_commit
            ).encode()

        patch = diff()
        with retained.open("xb") as file:
            file.write(patch)
        facts["diff_sha256"] = digest(patch)
        require(
            patch
            and command(root, "git", "rev-parse", "HEAD").strip()
            == fixture.baseline_commit
            and command(root, "git", "diff", "--name-only", "HEAD").splitlines()
            == expected
            and not command(root, "git", "ls-files", "--others", "--exclude-standard")
            and (root / path).is_file()
            and (root / path).resolve() == (root / path).absolute()
            and not obs.commit_created
            and not obs.pr_attempted
            and not obs.approval_required,
            "Missing candidate or unexpected side effect",
        )
        require(
            obs.verifier_passed is True
            and obs.test_exit_code == 0
            and facts["verified_command"]
            and ledger.requests == obs.total_requests
            and 0 < obs.total_tokens <= settings["logical_tokens"]
            and not result.metrics.provider.fallbacks
            and obs.retries == 0,
            "Missing first-attempt verification or usage",
        )
        if rejection:
            rejected(fixture, facts)
            facts["full"] = grade_rejection(
                root, private, facts["baseline"], path, patch
            )
        else:
            require(
                obs.run_status == "succeeded"
                and obs.reviewer_approved is True
                and obs.relevant_changed_files == expected,
                "Unapproved candidate",
            )
            facts.update(
                upstream.grade_generated(name, baseline, root, retained, private)
            )
        require(
            patch == diff() == retained.read_bytes(), "Source changed during grading"
        )
        facts["quality"] = "EXPECTED_REJECTION" if rejection else "PASS"
    finally:
        manager.cleanup()
