"""Measure same-session authenticated recovery on an installed shell wheel."""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from importlib import metadata
from pathlib import Path

from agentbus.control.acceptance import _initialize_repository
from agentbus.shell import session as shell_session


def measure(home: Path, report: dict) -> None:
    os.environ.update(HOME=str(home), USERPROFILE=str(home))
    root = _initialize_repository(home / "task space", mixed_language=False)
    (root / "acceptance_tool.py").write_text(
        "def add(a, b): return a + b\n", encoding="utf-8"
    )
    for command in (
        ["add", "acceptance_tool.py"],
        ["commit", "-qm", "Complete tool fixture baseline"],
    ):
        subprocess.run(["git", "-C", str(root), *command], check=True, timeout=15)
    session = shell_session.Session(root)
    try:
        session.connect()
        session.execute("send Create and verify the deterministic calculator.")
        if session.review is None:
            raise RuntimeError("Task confirmation missing")
        session.execute("", confirmation=session.review.code)
        client = session.client
        if not session.run_id or client is None:
            raise RuntimeError("No accepted run")
        end = time.monotonic() + 90
        while time.monotonic() < end:
            run = client.run(session.run_id)
            if run.completed_at is not None:
                break
            time.sleep(0.3)
        else:
            raise RuntimeError("Run timeout")
        report["run_status"] = run.status
        if run.status != "succeeded":
            raise RuntimeError("Calculator failed")
        for _ in range(3):
            client.detach()
            start = time.perf_counter()
            client.reconnect()
            snapshot = client.snapshot(run.run_id)
            elapsed = (time.perf_counter() - start) * 1000
            report["snapshot_ms"].append(round(elapsed, 3))
            if (
                snapshot.run.run_id != run.run_id
                or snapshot.run.status != run.status
                or snapshot.gap
                or client.stale
            ):
                raise RuntimeError("Incorrect run after reconnect")
    finally:
        if session.client:
            session.client.shutdown()
        session.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    receipt = metadata.distribution("syndra").read_text("direct_url.json")
    if not receipt or not Path(shell_session.__file__).resolve().is_relative_to(
        Path(sys.prefix).resolve()
    ):
        raise RuntimeError("Use the installed local wheel with isolated Python")
    report = {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "wheel_sha256": json.loads(receipt)["archive_info"]["hashes"]["sha256"],
        "snapshot_ms": [],
        "result": "FAIL",
    }
    with args.output.open("x", encoding="utf-8") as output:
        try:
            with tempfile.TemporaryDirectory() as directory:
                measure(Path(directory), report)
            if max(report["snapshot_ms"]) < 5000:
                report["result"] = "PASS"
        finally:
            json.dump(report, output, indent=2)
    return int(report["result"] != "PASS")


if __name__ == "__main__":
    sys.exit(main())
