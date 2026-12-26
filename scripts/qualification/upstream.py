"""Run the complete pinned escape-string-regexp upstream test script on the calibrated cases."""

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
from .corpus import JS, benchmark, case
from .evidence import require

LOCK = "e529cad38b456f25cc380cbb2d4bab7776e7904837aa4f1407f0baeafa41ccb6"


def run(output, lock):
    raw = lock.read_bytes()
    require(
        digest(raw) == LOCK,
        "Use the reviewed dependency lock from the evidence package",
    )
    output.mkdir(parents=True, exist_ok=False)
    manager = RealRepositoryManager()
    report = {"source": JS[1], "lock": LOCK, "provider": None, "checks": {}}
    try:
        pin = manager.clone(benchmark("line-breaks"))
        root = manager.session_root / "upstream"
        shutil.copytree(pin, root, ignore=shutil.ignore_patterns(".git"))
        (root / "package-lock.json").write_bytes(raw)
        npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
        require(npm, "Missing npm")
        env = {
            key: value
            for key, value in safe_child_environment().items()
            if not key.upper().startswith(("NPM_", "NODE_"))
        }
        env.update(NPM_CONFIG_USERCONFIG=os.devnull, NO_UPDATE_NOTIFIER="1", CI="true")

        def command(*args):
            return subprocess.run(
                args, cwd=root, env=env, check=False, timeout=180, capture_output=True
            )

        report["node"] = command("node", "--version").stdout.decode("ascii").strip()
        require(report["node"] == "v22.22.0", "Use the reviewed Node version")
        install = command(npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund")
        require(install.returncode == 0, "Failed locked install")
        require(
            json.loads((root / "package.json").read_bytes())["scripts"]["test"]
            == "xo && ava && tsd",
            "Unexpected upstream test recipe",
        )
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
            proc = command(npm, "test", "--ignore-scripts")
            log = proc.stdout + proc.stderr
            report["checks"][name] = {
                "exit": proc.returncode,
                "ava_three_passed": b"3 tests passed" in log,
                "log_sha256": digest(log),
            }
            (output / f"{name}.log").write_bytes(log)
            require(
                proc.returncode == 0 and b"3 tests passed" in log,
                "Incomplete upstream checks",
            )
    finally:
        persist(output / "upstream.json", report)
        manager.cleanup()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--lock", type=Path, required=True)
    args = parser.parse_args()
    run(args.output, args.lock)
