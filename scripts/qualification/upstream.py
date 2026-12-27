"""Pinned escape-string-regexp tests. Scripted calibration and generated diffs stay separate."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
from pathlib import Path

from agentbus.evaluation.benchmarks import RealRepositoryManager
from agentbus.security.redaction import safe_child_environment

from .azure_budget import digest, persist
from .corpus import JS, benchmark, case, command, independent_js, review_diff
from .evidence import require

LOCK = "e529cad38b456f25cc380cbb2d4bab7776e7904837aa4f1407f0baeafa41ccb6"
NODE = "v22.22.0"
INSTALL = ("ci", "--ignore-scripts", "--no-audit", "--no-fund")
TEST = ("test", "--ignore-scripts")
RECIPE = "xo && ava && tsd"


def _run(root, *args):
    env = {
        key: value
        for key, value in safe_child_environment().items()
        if not key.upper().startswith(("NPM_", "NODE_", "SYNDRA_", "AZURE_", "OPENAI_"))
    }
    env.update(NPM_CONFIG_USERCONFIG=os.devnull, NO_UPDATE_NOTIFIER="1", CI="true")
    return subprocess.run(
        args, cwd=root, env=env, check=False, timeout=180, capture_output=True
    )


def _npm():
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    require(npm, "Missing npm")
    return npm


def install(pin, root, lock):
    """Copy the unmodified pin into a separate, credential-free grading fixture."""
    raw = lock.read_bytes()
    require(
        digest(raw) == LOCK,
        "Use the reviewed dependency lock from the evidence package",
    )
    require(
        command(pin, "git", "rev-parse", "HEAD").strip() == JS[1]
        and not command(pin, "git", "status", "--porcelain"),
        "Dirty or incorrect upstream pin",
    )
    shutil.copytree(pin, root, ignore=shutil.ignore_patterns(".git"))
    (root / "package-lock.json").write_bytes(raw)
    node = _run(root, "node", "--version")
    require(
        node.returncode == 0 and node.stdout.decode("ascii").strip() == NODE,
        "Use the reviewed Node version",
    )
    require(_run(root, _npm(), *INSTALL).returncode == 0, "Failed locked install")


def check(root, log):
    require(
        json.loads((root / "package.json").read_bytes())["scripts"]["test"] == RECIPE
        and digest((root / "package-lock.json").read_bytes()) == LOCK,
        "Unexpected upstream test recipe",
    )
    proc = _run(root, _npm(), *TEST)
    data = proc.stdout + proc.stderr
    with log.open("xb") as file:
        file.write(data)
    return {
        "exit": proc.returncode,
        "ava_three_passed": b"3 tests passed" in data,
        "log_sha256": digest(data),
    }


def passed(result):
    require(
        result["exit"] == 0 and result["ava_three_passed"], "Incomplete upstream checks"
    )


def grade_generated(name, root, source, retained, output):
    """Verify a retained generated patch against the runtime fixture and the upstream pin.

    The caller supplies a separately installed pristine baseline. Do not execute
    patch directives or copy a generated manifest, test suite or dependency tree.
    """
    require(name in {"docs", "refactor", "line-breaks"}, "Unknown generated JS case")
    (path,) = benchmark(name).task.expected_files
    patch = retained.read_bytes()
    require(
        patch
        and patch == command(source, "git", "diff", "--no-ext-diff", "HEAD").encode()
        and not command(source, "git", "ls-files", "--others", "--exclude-standard"),
        "Retained diff mismatch",
    )
    review_diff(
        name,
        command(source, "git", "diff", "--name-only", "HEAD").splitlines(),
        patch.decode(),
    )
    candidate = source / path
    original = command(source, "git", "show", "HEAD:" + path)
    require(
        candidate.is_file()
        and candidate.resolve() == candidate.absolute()
        and not candidate.is_symlink()
        and candidate.stat().st_size <= 65536
        and original == (root / path).read_text(encoding="utf-8"),
        "Invalid submitted path or mismatched baseline",
    )
    raw = candidate.read_bytes()
    (root / path).write_bytes(raw)
    checks = independent_js(root, name)
    status = check(root, output / "generated.log")
    passed(status)
    require(
        raw == candidate.read_bytes() == (root / path).read_bytes()
        and patch
        == retained.read_bytes()
        == command(source, "git", "diff", "--no-ext-diff", "HEAD").encode(),
        "Candidate changed during grading",
    )
    return {
        "assertions": checks,
        "upstream": status,
        "submitted_sha256": digest(raw),
        "diff_sha256": digest(patch),
    }


def run(output, lock):
    output.mkdir(parents=True, exist_ok=False)
    manager = RealRepositoryManager()
    report = {"source": JS[1], "lock": LOCK, "provider": None, "checks": {}}
    try:
        pin = manager.clone(benchmark("line-breaks"))
        root = manager.session_root / "upstream"
        install(pin, root, lock)
        report["node"] = NODE
        for name in ("baseline", "line-breaks", "refactor", "docs"):
            for path in ("index.js", "readme.md"):
                shutil.copyfile(pin / path, root / path)
            if name != "baseline":
                repo = shutil.copytree(pin, manager.session_root / name)
                out = output / name
                out.mkdir()
                result = case(name, repo, out)
                persist(out / "summary.json", result)
                path = benchmark(name).task.expected_files[0]
                shutil.copyfile(repo / path, root / path)
            result = check(root, output / f"{name}.log")
            report["checks"][name] = result
            passed(result)
    finally:
        persist(output / "upstream.json", report)
        manager.cleanup()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--lock", type=Path, required=True)
    args = parser.parse_args()
    run(args.output, args.lock)
