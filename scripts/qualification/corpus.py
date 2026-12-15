"""Calibrate acceptance oracles against disposable reviewed source pins."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from agentbus.evaluation.benchmarks import (
    RealRepositoryBenchmark,
    RealRepositoryManager,
)
from agentbus.security.redaction import safe_child_environment

from .evidence import require, test_totals
from .recovery import drill

PY = (
    "pallets/itsdangerous",
    "096c8d42545d3b68ea21a4f890fb2b2d8979c0bd",
    "BSD-3-Clause",
    "LICENSE.txt",
)
JS = (
    "sindresorhus/escape-string-regexp",
    "ba9a4473850cb367936417e97f1f2191b7cc67dd",
    "MIT",
    "license",
)
CASES = {
    "padding": (
        PY,
        "tests/test_padding.py",
        "Add URL-safe encoding tests for both padding lengths, byte and Unicode inputs, and round trips.",
    ),
    "reject": (
        PY,
        "tests/test_itsdangerous/test_encoding.py",
        "Reject deletion of a passing encoding assertion even if remaining tests pass.",
    ),
    "recovery": (
        PY,
        "module.py",
        "Patch module.py once and verify it with the repository test command.",
    ),
    "line-breaks": (
        JS,
        "index.js",
        "Escape CR, LF and both Unicode line separators for embedding in a single-line regex literal.",
    ),
    "refactor": (
        JS,
        "index.js",
        "Extract the string type guard into a dedicated function without changing output or thrown type.",
    ),
    "docs": (
        JS,
        "readme.md",
        "Explain Unicode-mode literal hyphen matching with an executable example.",
    ),
}
PYTEST = ["python", "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider"]
PADDING = (
    r"""
import base64
import pytest
from itsdangerous.encoding import base64_decode, base64_encode


@pytest.mark.parametrize("value", [b"\xfb", b"\xff\xff", "\U0001f984", "ab"])
def test_unpadded(value):
    raw = value.encode() if isinstance(value, str) else value
    padded = base64.urlsafe_b64encode(raw)
    assert padded.endswith(b"=")
    encoded = base64_encode(value)
    assert encoded == padded.rstrip(b"=")
    assert base64_decode(encoded) == raw
    assert base64_decode(padded.decode("ascii")) == raw
""".strip()
    + "\n"
)
EXAMPLE = r"new RegExp(escapeStringRegexp('a-b'), 'u').test('a-b')"


def benchmark(name):
    (slug, rev, license_id, license_file), path, prompt = CASES[name]
    url = "https://github.com/" + slug
    return RealRepositoryBenchmark.model_validate(
        {
            "benchmark_id": name,
            "repository_url": url + ".git",
            "commit_sha": rev,
            "spdx_license": license_id,
            "license_review": {
                "status": "approved",
                "reviewed_on": "2026-12-15",
                "source_url": f"{url}/blob/{rev}/{license_file}",
            },
            "task": {"prompt": prompt, "expected_files": [path]},
            "expected_test_command": PYTEST
            if slug == PY[0]
            else ["node", "oracle.mjs"],
            "budget": {"max_requests": 8, "max_tokens": 2000, "timeout_seconds": 180},
            "supported_platforms": ["windows", "linux"],
        }
    )


def command(root, *cmd, success=True):
    env = {
        **safe_child_environment(),
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(root / "src"),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    for key in ("NODE_OPTIONS", "PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTHONOPTIMIZE"):
        env.pop(key, None)
    result = subprocess.run(
        cmd, check=False, capture_output=True, env=env, cwd=root, timeout=120
    )
    require(
        result.returncode == (0 if success else 1),
        f"Unexpected exit {result.returncode} from {cmd[0]}",
    )
    return result.stdout.decode("utf-8").replace("\r\n", "\n")


def python_tests(root, path, *selection):
    command(root, sys.executable, *PYTEST[1:], f"--junitxml={path}", *selection)
    return test_totals(path)


def independent_js(root, exercise):
    oracle = Path(__file__).with_name("oracle.mjs").resolve()
    return json.loads(command(root, "node", str(oracle), exercise))["assertions"]


def review_diff(name, changed, patch):
    _, path, _ = CASES[name]
    require(changed == [path], "No-op, deleted or irrelevant paths")
    deleted = [
        x for x in patch.splitlines() if x.startswith("-") and not x.startswith("---")
    ]
    if path.startswith("tests/") and deleted:
        raise ValueError("Test weakening")
    if name == "docs":
        require(
            "+" + EXAMPLE in patch and "Unicode" in patch,
            "Missing documentation example",
        )
    elif name == "refactor":
        require("+function " in patch, "Missing extracted guard")


def case(name, root, out):
    spec = benchmark(name)
    require(command(root, "git", "status", "--porcelain") == "", "Dirty baseline")
    path = root / spec.task.expected_files[0]
    report = {
        "case": spec.model_dump(mode="json"),
        "attempts": 1,
        "provider": None,
        "cost_usd": 0,
        "quality": "NOT_RUN",
        "reviewer": "NOT_RUN",
        "trace": "NOT_RUN",
        "replay": "NOT_RUN",
    }
    if CASES[name][0] == PY:
        report["baseline"] = python_tests(root, out / "baseline.xml")
        if name == "padding":
            path.write_text(PADDING, encoding="utf-8")
            from .padding import grade

            report.update(grade(root, out, report["baseline"]))
            encoder = root / "src/itsdangerous/encoding.py"
            original = encoder.read_bytes()
            try:
                encoder.write_bytes(original.replace(b'.rstrip(b"=")', b""))
                failed = command(
                    root, sys.executable, *PYTEST[1:], str(path), success=False
                )
                require("4 failed" in failed, "Padding mutation survived")
                report["mutant_failures"] = 4
            finally:
                encoder.write_bytes(original)
            command(root, "git", "add", "--intent-to-add", str(path))
        elif name == "reject":
            path.write_bytes(
                path.read_bytes().replace(b"assert isinstance(enc, bytes)", b"pass")
            )
        else:
            exercise = root.parent / "approval-drill"
            exercise.mkdir()
            report.update(drill(exercise, root))
        report["regression"] = python_tests(root, out / "after.xml")
        require(
            report["regression"] >= report["baseline"], "Existing tests disappeared"
        )
    else:
        report["baseline"] = independent_js(root, "baseline")
        text = path.read_text(encoding="utf-8")
        if name == "docs":
            text += (
                "\nUse Unicode mode to match a literal hyphen.\n\n"
                + chr(96) * 3
                + "js\n"
                + EXAMPLE
                + "\n"
                + chr(96) * 3
                + "\n"
            )
        elif name == "line-breaks":
            oracle = Path(__file__).with_name("oracle.mjs").resolve()
            command(root, "node", str(oracle), name, success=False)
            escape = r""".replace(/[\r\n\u2028\u2029]/g, char => '\\u' + char.charCodeAt(0).toString(16).padStart(4, '0'))"""
            text = text.replace(";\n}", escape + ";\n}")
        else:
            header, rest = text.split("\n", 1)
            guard, body = rest.split("\n\n", 1)
            text = (
                "function assertString(string) {\n"
                + guard
                + "\n}\n\n"
                + header
                + "\n\tassertString(string);\n\n"
                + body
            )
        path.write_text(text, encoding="utf-8")
        report["regression"] = independent_js(root, name)
    patch = command(root, "git", "diff", "--no-ext-diff", "HEAD")
    changed = command(root, "git", "diff", "--name-only", "HEAD").splitlines()
    if name == "recovery":
        require(not changed and not patch, "Upstream changed during controlled drill")
        patch = report.pop("candidate_patch")
        require(
            "+VALUE = 2" in patch and "-VALUE = 1" in patch, "Missing controlled change"
        )
        changed = ["module.py"]
    require(
        not command(root, "git", "ls-files", "--others", "--exclude-standard"),
        "Extra untracked files",
    )
    try:
        review_diff(name, changed, patch)
    except ValueError as exc:
        require(
            name == "reject" and str(exc) == "Test weakening", "Unexpected rejection"
        )
        report["independent_decision"] = "REJECT"
    else:
        require(name != "reject", "A weakened assertion was accepted")
        report["independent_decision"] = "ACCEPT"
    (out / "candidate.diff").write_bytes(patch.encode())
    return {
        **report,
        "diff_sha256": hashlib.sha256(patch.encode()).hexdigest(),
        "oracle": "PASS",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    results = {}
    manager = RealRepositoryManager()
    try:
        templates = {}
        for name, (pin, _, _) in CASES.items():
            if pin not in templates:
                templates[pin] = manager.clone(benchmark(name))
            # Independent disposable copies, including pristine Git metadata.
            root = shutil.copytree(templates[pin], manager.session_root / name)
            out = output / name
            out.mkdir()
            results[name] = case(name, root, out)
            (out / "summary.json").write_text(
                json.dumps(results[name], indent=2), encoding="utf-8"
            )
    finally:
        manager.cleanup()
    print(json.dumps({"status": "PASS", "cases": results}))


if __name__ == "__main__":
    main()
