"""Run authority and response-loss regressions on an owned temporary remote_apply cluster."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from xml.etree import ElementTree

from scripts.enterprise_patroni_acceptance import ROOT, laboratory
from scripts.qualification_enterprise import cmd, environment, preflight

TESTS = (
    "test_external_effects.py::test_effect_recovery_under_authenticated_traffic",
    "test_runtime.py",
    "test_authority_kernel.py",
    "test_admission.py",
    "test_workflow_counter.py",
    "test_workflows.py",
    "test_action_recovery.py",
    "test_recovery_gate.py::test_restored_snapshot_quarantines_revoked_identity_and_consumed_approval",
)


def inspect_results(stdout, junit):
    cases = []
    for case in ElementTree.parse(junit).iter("testcase"):
        status = next((tag for tag in ("failure", "error", "skipped") if case.find(tag) is not None), "passed")
        cases.append({"suite": case.attrib["classname"], "case": case.attrib["name"], "status": status})
    drills = []
    for match in re.finditer(rb"recovery-drill (\{[^\r\n]+\})", stdout):
        row = json.loads(match[1])
        if (row["fault"] not in {"kill", "isolate"}
                or not re.fullmatch("[0-9a-f]{32}", row["operation"])
                or not re.fullmatch("[0-9a-f]{64}", row["receipt_sha256"])
                or row["target_calls"] != 1 or row["revision_history_rows"] != 1
                or row["fence"][0] != 1 or row["fence"][1] <= 1
                or not 0 < row["traffic_before_fault"] < row["traffic"]["evaluated"]):
            raise ValueError("Incomplete recovery proof")
        drills.append(row)
    return {"cases": cases, "drills": drills}


def run(report):
    # No output or DSN values from the test runner enter the evidence package.
    with laboratory() as lab, tempfile.TemporaryDirectory() as temporary:
        primary, _ = lab.wait_synced()
        env = {
            **environment(),
            "SYNDRA_ENTERPRISE_DB_DURABILITY": "remote_apply",
            "SYNDRA_ENTERPRISE_TEST_ADMIN_DSN": lab.dsn(node=primary),
            "SYNDRA_ENTERPRISE_TEST_DSN": lab.dsn(node=primary, service=True),
        }
        junit = Path(temporary) / "results.xml"
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-s", "--tb=short", f"--junitxml={junit}",
             *("tests/enterprise/" + case for case in TESTS)],
            cwd=ROOT, env=env, capture_output=True, timeout=450, check=False,
        )
        report["returncode"] = result.returncode
        report.update(inspect_results(result.stdout, junit))
        if (result.returncode != 0 or not report["cases"]
                or any(c["status"] != "passed" for c in report["cases"])
                or sorted(row["fault"] for row in report["drills"]) != ["isolate", "kill"]
                or len({row["operation"] for row in report["drills"]}) != 2):
            raise ValueError("One or more required recovery drills or authority regressions did not pass")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    report = {
        "version": 1, "status": "BLOCKED", "candidate": args.candidate, "tests": TESTS,
        "scope": "Disposable Patroni simulation, native workers, real TCP invoice fixture and authenticated traffic",
        "started_epoch_s": time.time(),
    }
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream)
    try:
        report["inputs"] = preflight(args.candidate)
        if os.getenv("PYTHONOPTIMIZE"):
            raise ValueError("Assertions must be enabled")
        report["status"] = "FAIL"
        run(report)
        if (cmd("docker", "ps", "-q") or cmd("git", "rev-parse", "HEAD") != args.candidate
                or cmd("git", "status", "--porcelain")):
            raise ValueError("Owned cleanup or candidate consistency failed")
        report["status"] = "PASS"
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, ElementTree.ParseError) as exc:
        report["error"] = type(exc).__name__
    finally:
        report["finished_epoch_s"] = time.time()
        args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(report["status"], hashlib.sha256(args.output.read_bytes()).hexdigest())
    return 0 if report["status"] == "PASS" else 2


if __name__ == "__main__":
    raise SystemExit(main())
