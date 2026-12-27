"""Preserve the final state of one disposable load database before its owner removes it."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from scripts.enterprise_workflow_evidence import MAX_WORKFLOWS, private_directory

# A load-digest submission has one step, at most two attempts, and a small
# sequence of runtime audit events. Fetch one extra row to detect overflow.
_LIMITS = {"runs": MAX_WORKFLOWS, "jobs": MAX_WORKFLOWS, "attempts": 2 * MAX_WORKFLOWS, "audit": 400_000}
_BEGIN = "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY"
_SETTINGS = "SET LOCAL row_security = off; SET LOCAL statement_timeout = '30s'"
# Only synthetic identities, digests and lifecycle facts. Do not export input
# documents, trace headers, bearer material, full job results or audit details.
_QUERY = f"""
SELECT json_build_object(
    'database', current_database(), 'captured_at', transaction_timestamp(),
    'read_only', current_setting('transaction_read_only'), 'standby', pg_is_in_recovery(),
    'runs', (SELECT coalesce(json_agg(r), '[]') FROM (
        SELECT tenant_id AS tenant, id AS run_id, requester_id, definition_id, revision,
               idempotency_key AS offer_id, status, created_at, updated_at, deadline_at,
               paused, cancel_requested, stop_reason
        FROM syndra_enterprise.runtime_workflow_runs LIMIT {_LIMITS['runs'] + 1}
    ) r),
    'jobs', (SELECT coalesce(json_agg(j), '[]') FROM (
        SELECT tenant_id AS tenant, id AS job_id, requester_id, workflow_run_id AS run_id,
               workflow_step, kind, input_hash, status, attempt, fence, worker_id, effect_started,
               created_at, updated_at, available_at, lease_expires_at, error_code,
               available_at > transaction_timestamp() AS future,
               result->'match' AS matched, result->>'observed_sha256' AS observed_sha256,
               result->>'expected_sha256' AS expected_sha256
        FROM syndra_enterprise.runtime_jobs LIMIT {_LIMITS['jobs'] + 1}
    ) j),
    'attempts', (SELECT coalesce(json_agg(a), '[]') FROM (
        SELECT tenant_id AS tenant, job_id, attempt, fence, worker_id, status, error_code,
               effect_started, finished_at
        FROM syndra_enterprise.runtime_attempts LIMIT {_LIMITS['attempts'] + 1}
    ) a),
    'audit', (SELECT coalesce(json_agg(e), '[]') FROM (
        SELECT tenant_id AS tenant, sequence, kind, actor_id, target_id, created_at, digest,
               previous_digest, details->'attempt' AS attempt, details->'fence' AS fence
        FROM syndra_enterprise.audit_events WHERE kind LIKE 'runtime.%' LIMIT {_LIMITS['audit'] + 1}
    ) e)
) AS snapshot
"""


def local_snapshot(compose):
    sql = f"{_BEGIN}; {_SETTINGS}; {_QUERY}; ROLLBACK"
    return json.loads(compose("exec", "-T", "db", "psql", "-XAtq", "-v", "ON_ERROR_STOP=1",
                              "-U", "syndra_preview_admin", "-d", "syndra", "-c", sql))


def patroni_snapshot(lab, database):
    with lab.connect(database=database) as conn:
        conn.execute(_BEGIN)
        conn.execute(_SETTINGS)
        return conn.execute(_QUERY).fetchone()["snapshot"]


def _reconcile(folder, identity, state):
    """Link admitted work without treating a later observation as a measured success."""
    runs = {(r["tenant"], r["offer_id"]): r for r in state["runs"]}
    jobs = {(j["tenant"], j["run_id"]): j for j in state["jobs"] if j["run_id"]}
    queued = {(e["tenant"], e["target_id"], e["actor_id"]) for e in state["audit"]
              if e["kind"] == "runtime.workflow.queued"}
    if len(runs) != len(state["runs"]) or len(jobs) != len(runs):
        raise ValueError("Expected a unique digest job per admitted workflow")
    digest = hashlib.sha256()
    seen = set()
    with (folder / "workflow-observations.jsonl").open("rb") as stream:
        while line := stream.readline(2049):
            if len(seen) >= MAX_WORKFLOWS or len(line) > 2048 or not line.endswith(b"\n"):
                raise ValueError("Workflow journal limit exceeded")
            digest.update(line)
            item = json.loads(line)
            key = (item["tenant"], item["offer_id"])
            if key in seen or any(item[k] != identity[k] for k in ("project", "database")):
                raise ValueError("Foreign or duplicate workflow observation")
            seen.add(key)
            run = runs.pop(key, None)
            if run is None:
                if item["run_id"] is not None or item["job_id"] is not None:
                    raise ValueError("Observed workflow is missing from the database")
                continue
            job_key = (run["tenant"], run["run_id"])
            job = jobs[job_key]
            if (any(item[k] != run[k] for k in ("requester_id", "definition_id", "revision"))
                    or item["run_id"] not in (None, run["run_id"])
                    or item["job_id"] not in (None, job["job_id"])
                    or job["requester_id"] != run["requester_id"] or (*job_key, run["requester_id"]) not in queued):
                raise ValueError("Workflow identity or audit mismatch")
    if runs:
        raise ValueError("Admitted workflow lacks a private observation")
    return {"observations": len(seen), "observations_sha256": digest.hexdigest()}


def _capture(folder, identity, query):
    state = query()
    if (state["database"] != identity["database"] or state["read_only"] != "on"
            or state["standby"] is not False):
        raise ValueError("Unexpected snapshot database or transaction")
    for key, limit in _LIMITS.items():
        if not isinstance(state[key], list) or len(state[key]) > limit:
            raise ValueError("Workflow snapshot incomplete")
    counts = Counter(
        ("queued_future" if j["future"] else "queued_due") if j["status"] == "queued" else j["status"]
        for j in state["jobs"]
    )
    payload = json.dumps({**identity, "state": state, "job_counts": counts},
                         allow_nan=False, separators=(",", ":")).encode("utf-8")
    path = folder / "workflow-state.json"
    with path.open("xb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    if path.read_bytes() != payload:
        raise ValueError("Snapshot readback failed")
    return {"snapshot_sha256": hashlib.sha256(payload).hexdigest(), "job_counts": counts,
            **_reconcile(folder, identity, state)}


@contextmanager
def retain_trial(output: Path, project: str, database: str, *, stop, query, storage_project=None):
    """A normal context exit authorizes teardown. The caller must default to stop-only."""
    if not re.fullmatch(r"syndra-enterprise-load-[0-9a-f]{8}", project):
        raise ValueError("A unique load project is required")
    if storage_project is None:
        if database != "syndra":
            raise ValueError("Expected the local benchmark database")
    elif (not re.fullmatch(r"syndra-patroni-qualification-[0-9a-f]{12}", storage_project)
          or not re.fullmatch(r"load_case_[1-9][0-9]?", database)):
        raise ValueError("Expected a disposable Patroni load case")
    folder = private_directory(output)
    identity = {"project": project, "database": database, "storage_project": storage_project or project,
                "phase": "post_measurement", "schema": 1}
    with (folder / "cleanup.jsonl").open("x", encoding="utf-8", newline="\n") as stream:
        def record(decision, **details):
            row = {**identity, "utc": datetime.now(UTC).isoformat(), "decision": decision, **details}
            stream.write(json.dumps(row) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

        record("preserve_unless_verified")
        completed = False
        try:
            yield
            completed = True
        finally:
            start = time.monotonic()
            try:
                stop()
                receipt = _capture(folder, identity, query)
            except BaseException as error:  # noqa: BLE001 - redact database errors, also retain on interruption.
                record("preserve_capture_failed", error_type=type(error).__name__,
                       reconciliation_seconds=time.monotonic() - start)
                raise RuntimeError("Workflow capture failed. Preserve the stopped fixture volumes.") from None
            record("cleanup_authorized" if completed else "preserve_driver_failed",
                   reconciliation_seconds=time.monotonic() - start, **receipt)


@contextmanager
def patroni_trial(lab, output, project, database, stop):
    # laboratory() owns the shared cluster, including earlier trial databases.
    # Never let its outer finally remove those volumes after a capture failure.
    lab.preserve_volumes = True
    with retain_trial(
        output, project, database, storage_project=lab.project, stop=stop,
        query=lambda: patroni_snapshot(lab, database),
    ):
        yield
    lab.preserve_volumes = False
