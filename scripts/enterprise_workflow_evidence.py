"""Private, bounded observations for the disposable load-digest workflow only."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import stat
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from agentbus.enterprise.runtime.models import digest

MAX_POLLS = 20
MAX_WORKFLOWS = 60_000
_ID = re.compile("[0-9a-f]{32}")
_HASH = re.compile("[0-9a-f]{64}")


def private_directory(output: Path) -> Path:
    """Keep primary evidence out of public report trees and CI uploads."""
    key = hashlib.sha256(os.fsencode(output.resolve())).hexdigest()
    root = Path.home() / ".syndra" / "benchmark-evidence"
    for path in (root.parent, root, root / key):
        path.mkdir(mode=0o700, exist_ok=True)
        meta = path.lstat()
        if not stat.S_ISDIR(meta.st_mode) or getattr(meta, "st_reparse_tag", 0):
            raise ValueError("Invalid private evidence directory")
        if path == root.parent:
            continue
        if os.name == "nt":
            system = Path(os.environ["SystemRoot"]) / "System32"
            identity = subprocess.check_output([system / "whoami.exe", "/user", "/fo", "csv", "/nh"])
            sid = next(csv.reader([identity.decode("ascii", errors="replace")]))[-1]
            if not re.fullmatch(r"S-1-[0-9-]+", sid):
                raise ValueError("Missing private evidence owner")
            subprocess.run(
                [system / "icacls.exe", path, "/inheritance:r", "/grant:r", f"*{sid}:(OI)(CI)F"],
                check=True, capture_output=True,
            )
        elif meta.st_uid != os.getuid() or meta.st_mode & 0o077:
            raise ValueError("Require owner-only benchmark evidence directory")
    return root / key


@dataclass
class WorkflowObservation:
    tenant: str
    requester_id: str
    revision: int
    offer_id: str
    definition_id: str = "load-digest"
    run_id: str | None = None
    job_id: str | None = None
    polls: int = 0
    last_http_status: int | None = None
    last_status: str | None = None
    last_status_poll: int | None = None
    observed_at_ns: int | None = None
    returned_expected_sha256: str | None = None
    observed_sha256: str | None = None
    match: bool | None = None

    @property
    def expected_sha256(self) -> str:
        return digest({"fixture": self.tenant, "approved": True})

    def evaluate(self, run: dict) -> str:
        """Return running only for a pollable observation of this exact run."""
        if not isinstance(run, dict) or not isinstance(run.get("id"), str) or not _ID.fullmatch(run["id"]):
            return "workflow_invalid_evidence"
        if (run.get("requester_id") != self.requester_id
                or run.get("definition_id") != self.definition_id or type(run.get("revision")) is not int
                or run["revision"] != self.revision or self.run_id not in (None, run["id"])):
            return "workflow_identity_mismatch"
        self.run_id = run["id"]
        steps = run.get("steps")
        if not isinstance(steps, list) or len(steps) != 1 or not isinstance(steps[0], dict):
            return "workflow_invalid_evidence"
        step = steps[0]
        job = step.get("id")
        if (not isinstance(job, str) or not _ID.fullmatch(job)
                or step.get("workflow_step") != "digest" or step.get("kind") != "digest.verify.v1"):
            return "workflow_invalid_evidence"
        if self.job_id not in (None, job):
            return "workflow_identity_mismatch"
        self.job_id = job
        status = run.get("status")
        if status not in ("running", "failed", "cancelled", "uncertain", "succeeded"):
            return "workflow_invalid_evidence"
        self.last_status_poll = self.polls
        self.last_status = status
        self.observed_at_ns = time.time_ns()
        if status == "running":
            return "running"
        result = step.get("result")
        if isinstance(result, dict):
            if type(result.get("match")) is bool:
                self.match = result["match"]
            expected = result.get("expected_sha256")
            if isinstance(expected, str) and _HASH.fullmatch(expected):
                self.returned_expected_sha256 = expected
            observed = result.get("observed_sha256")
            if isinstance(observed, str) and _HASH.fullmatch(observed):
                self.observed_sha256 = observed
        if status != "succeeded":
            return "workflow_" + status
        if (step.get("status") != "succeeded" or self.match is None or self.observed_sha256 is None
                or self.returned_expected_sha256 is None):
            return "workflow_invalid_evidence"
        if not self.match or not (self.returned_expected_sha256 == self.observed_sha256 == self.expected_sha256):
            return "workflow_result_mismatch"
        return "ok"


class WorkflowJournal:
    """Single event-loop writer. Never serialize HTTP bodies, traces or exception text."""

    def __init__(self, output: Path, project: str, database: str, harness: str, application: str, image: str):
        self.identity = dict(project=project, database=database, harness_commit=harness,
                             service_commit=application, service_image=image)
        self.remaining = MAX_WORKFLOWS
        self.path = private_directory(output) / "workflow-observations.jsonl"

    def __enter__(self):
        self.stream = self.path.open("xb")
        return self

    def __exit__(self, *args):
        with self.stream:
            os.fsync(self.stream.fileno())

    def reserve(self):
        if self.remaining == 0:
            raise ValueError("Workflow observation limit reached before submission")
        self.remaining -= 1

    def record(self, observation: WorkflowObservation, *, measured: bool, scheduled_us: int,
               started_ns: int, outcome: str, latency_ms: int, offer_index: int | None) -> None:
        record = dict(**self.identity, **asdict(observation), expected_sha256=observation.expected_sha256,
                      measured=measured, scheduled_us=scheduled_us, started_ns=started_ns,
                      finished_ns=time.time_ns(), outcome=outcome, latency_ms=latency_ms, offer_index=offer_index)
        line = json.dumps(record, separators=(",", ":")).encode() + b"\n"
        if len(line) > 2048:
            raise ValueError("Oversized workflow observation")
        self.stream.write(line)
        self.stream.flush()
