"""One operator-authorized, pinned live task with an independent test oracle."""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from agentbus.evaluation.benchmarks import (
    RealRepositoryManager,
    RealRepositoryManifest,
    suite_from_manifest,
)
from agentbus.evaluation.budget import EvaluationBudget
from agentbus.evaluation.fixtures import FixtureRepositoryManager
from agentbus.evaluation.runner import LiveRuntimeBackend
from agentbus.evaluation.suites import builtin_variants
from agentbus.security.redaction import redact_text

from .corpus import PYTEST, benchmark, command, python_tests, review_diff
from .evidence import require

TASK = benchmark("padding").task.prompt + (
    " Create only tests/test_padding.py. Include actual inputs producing both one and two '=' characters,"
    " non-ASCII text encoded as UTF-8, bytes, both URL-safe alphabet substitutions and round trips"
    " through itsdangerous.encoding. Only decode valid ASCII Base64, with and without padding."
    " Do not require non-ASCII decoder input to be ignored."
    " No source, dependency or configuration changes."
)
RUNTIME_TOKENS = 80000
SECONDS = 600
MUTATIONS = {
    "one-pad": (
        b'.rstrip(b"=")',
        b'.rstrip(b"=") + (b"=" if len(string) % 3 == 2 else b"")',
    ),
    "two-pad": (
        b'.rstrip(b"=")',
        b'.rstrip(b"=") + (b"==" if len(string) % 3 == 1 else b"")',
    ),
    "decode": (b"return base64.urlsafe_b64decode(string)", b'return b"corrupt"'),
    "unicode": (
        b"string = want_bytes(string)",
        b'string = string.encode("ascii") if isinstance(string, str) else string',
    ),
    "alphabet": (b"base64.urlsafe_b64encode(string)", b"base64.b64encode(string)"),
    "padded-decode": (
        b'string += b"=" * (-len(string) % 4)',
        b'if string.endswith(b"="): return b"corrupt"\n    string += b"=" * (-len(string) % 4)',
    ),
}


def grade(root, out, baseline):
    """Run only in a disposable checkout with no provider credentials."""
    root = root.resolve(strict=True)
    path = root / "tests/test_padding.py"
    require(
        path.is_file() and not path.is_symlink() and path.resolve() == path.absolute(),
        "Missing test file",
    )
    require(path.stat().st_size <= 32000, "Oversized test")
    submitted = path.read_bytes()
    tests = python_tests(root, out / "targeted.xml", str(path))
    full = python_tests(root, out / "after.xml")
    require(full == baseline + tests, "New tests not independently discoverable")
    encoder = root / "src/itsdangerous/encoding.py"
    original = encoder.read_bytes()
    killed = []
    try:
        for label, (before, after) in MUTATIONS.items():
            require(original.count(before) == 1, "Encoder implementation changed")
            encoder.write_bytes(original.replace(before, after))
            report = out / f"mutation-{label}.xml"
            command(
                root,
                sys.executable,
                *PYTEST[1:],
                f"--junitxml={report}",
                str(path),
                success=False,
            )
            require(report.is_file(), "Mutation did not produce test evidence")
            cases = ET.parse(report).findall(".//testcase")
            require(
                len(cases) == tests
                and not any(
                    c.find("error") is not None or c.find("skipped") is not None
                    for c in cases
                )
                and any(c.find("failure") is not None for c in cases),
                "Mutation did not break a test",
            )
            killed.append(label)
    finally:
        encoder.write_bytes(original)
    require(path.read_bytes() == submitted, "Tests changed during grading")
    return {"targeted": tests, "full": full, "mutations": killed, "quality": "PASS"}


def wheel_origin(directory):
    import agentbus

    (wheel,) = directory.glob("syndra-*.whl")
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    installation = importlib.metadata.distribution("syndra")
    receipt = json.loads(installation.read_text("direct_url.json") or "{}")
    require(
        sys.flags.isolated
        and Path(agentbus.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
        and receipt["archive_info"]["hashes"]["sha256"] == digest,
        "Unbound installed candidate",
    )
    return digest


def run_task(case, fixture, ledger, facts, commands):
    budget = EvaluationBudget(
        max_requests=ledger.budget.request_limit,
        max_tokens=RUNTIME_TOKENS,
        timeout_seconds=SECONDS,
    )
    variant = builtin_variants()["durable-azure"]
    require(
        not variant.fallback_enabled and not variant.max_retries,
        "Unexpected retries or fallback",
    )
    result = LiveRuntimeBackend().execute(case, variant, fixture, budget)
    obs = result.observation
    facts.update(
        run_id=result.runtime_run_id,
        outcome=obs.run_status,
        verifier=obs.verifier_passed,
        reviewer=obs.reviewer_approved,
        reported_tokens=obs.total_tokens,
        retries=obs.retries,
        verifier_exit=obs.test_exit_code,
        verified_command=obs.test_command if obs.test_command in commands else None,
    )
    budget.check_time()
    return result


PYTHON_COMMANDS = (
    ["python", "-m", "pytest"],
    ["python", "-B", "-m", "pytest", "-p", "no:cacheprovider"],
)


def configure_pytest(source):
    # The managed verifier strips PYTHONPATH. Configure only this disposable baseline.
    project = source / "pyproject.toml"
    key = b"[tool.pytest.ini_options]"
    original = project.read_bytes()
    require(original.count(key) == 1, "Unknown pytest configuration")
    project.write_bytes(original.replace(key, key + b'\npythonpath = ["src"]'))


def execute(target, ledger, private, facts):
    manager = RealRepositoryManager()
    spec = benchmark("padding")
    facts.update(task=TASK, commit=spec.commit_sha, quality="NOT_RUN")
    try:
        source = manager.clone(spec)
        work = FixtureRepositoryManager(source.parent, private / "fixtures")
        manifest = RealRepositoryManifest(repositories=[spec])
        (case,) = suite_from_manifest(manifest, {"padding": source}).cases
        case = case.model_copy(
            update={
                "task_prompt": TASK,
                "parallel_mode": False,
                "maximum_workers": 1,
                "timeout_seconds": SECONDS,
            }
        )
        configure_pytest(source)
        fixture = work.create(case, "live-padding")
        root = fixture.repository
        facts["fixture_sha"] = fixture.baseline_commit
        facts["baseline"] = python_tests(root, target / "baseline.xml")
        require(not command(root, "git", "status", "--porcelain"), "Unclean baseline")
        result = run_task(case, fixture, ledger, facts, PYTHON_COMMANDS)
        obs = result.observation
        expected = spec.task.expected_files
        changed = command(
            root, "git", "diff", "--name-only", fixture.baseline_commit
        ).splitlines()
        others = command(
            root, "git", "ls-files", "--others", "--exclude-standard"
        ).splitlines()
        require(
            sorted(changed + others) == expected
            and obs.relevant_changed_files == expected
            and not obs.commit_created
            and not obs.pr_attempted,
            "Unexpected effects",
        )
        if others:
            command(root, "git", "add", "--intent-to-add", "--", *others)
        patch = command(root, "git", "diff", "--no-ext-diff", fixture.baseline_commit)
        with (private / "candidate.diff").open("xb") as retained:
            retained.write(patch.encode())
        review_diff("padding", expected, patch)
        require(
            patch and patch == redact_text(patch, max_chars=34000),
            "Patch requires restricted review",
        )
        (target / "candidate.diff").write_bytes(patch.encode())
        facts["diff_sha256"] = hashlib.sha256(patch.encode()).hexdigest()
        require(
            obs.run_status == "succeeded"
            and obs.verifier_passed is True
            and obs.reviewer_approved is True
            and obs.test_exit_code == 0
            and facts["verified_command"]
            and ledger.requests == obs.total_requests
            and 0 < obs.total_tokens <= RUNTIME_TOKENS
            and not result.metrics.provider.fallbacks,
            "Missing task, review, verification or usage facts",
        )
        facts.update(grade(root, target, facts["baseline"]))
        require(
            command(root, "git", "diff", "--no-ext-diff", fixture.baseline_commit)
            == patch,
            "Source changed while grading",
        )
    finally:
        manager.cleanup()
