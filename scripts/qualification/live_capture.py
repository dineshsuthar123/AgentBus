"""Capture durable attempt facts before teardown and replay a source-free export."""

from __future__ import annotations

import json
import socket
from pathlib import Path
from unittest.mock import patch

from agentbus.config import AgentBusConfig
from agentbus.models.router import ModelProviderFactory
from agentbus.replay.errors import ReplayIncompatibleError, ReplayInputUnavailableError
from agentbus.replay.service import TraceReplayService
from agentbus.trace.models import ReplayMode

from .azure_budget import digest, persist
from .evidence import require


def files(target):
    """Only inventory this helper's flat files, never follow generated links."""
    found = {}
    for path in sorted(target.iterdir()):
        require(path.is_file() and not path.is_symlink(), "Unexpected live artifact")
        if path.name != "inventory.json":
            found[path.name] = digest(path.read_bytes())
    return found


def replay(archive, root):
    workspace = root / "workspace"
    workspace.mkdir(parents=True, exist_ok=False)
    service = TraceReplayService(
        AgentBusConfig(workspace_dir=str(workspace), state_db=str(root / "replay.db"))
    )
    with (
        patch.object(
            socket.socket, "connect", side_effect=AssertionError("offline replay")
        ) as network,
        patch.object(
            ModelProviderFactory, "create", side_effect=AssertionError("offline replay")
        ) as provider,
    ):
        try:
            result = service.replay_archive(archive, mode=ReplayMode.OFFLINE).replay
        except (ReplayIncompatibleError, ReplayInputUnavailableError) as exc:
            receipt = {"status": "INCOMPATIBLE", "reason": type(exc).__name__}
        else:
            session = result.session
            require(
                session.provider_calls
                == session.network_calls
                == session.process_dispatches
                == 0,
                "Offline replay performed live work",
            )
            status = session.status.value
            if status == "succeeded":
                require(
                    result.source_status == result.replayed_status
                    and not session.missing_inputs
                    and not session.substitutions,
                    "Unfaithful offline replay",
                )
                status = "PASS"
            elif status in ("incompatible", "awaiting_input"):
                status = "INCOMPATIBLE"
            else:
                status = "FAIL"
            receipt = {
                "status": status,
                "session": session.status.value,
                "failure_category": session.failure_category,
                "missing_inputs": len(session.missing_inputs),
                "result_sha256": result.result_sha256,
                "source": session.source_run_id,
            }
        require(
            not network.called and not provider.called,
            "Offline replay attempted live work",
        )
        return {**receipt, "network_calls": 0, "provider_calls": 0}


def capture(private, target, facts):
    """The private directory survives exceptions, SIGKILL and failed export."""
    (database,) = (private / "fixtures").glob("*/*/runtime-state.db")
    owner = database.parent
    service = TraceReplayService(
        AgentBusConfig(workspace_dir=str(owner / "repo"), state_db=str(database))
    )
    (run,) = service.state_store.list_runs(limit=2)
    require(facts.get("run_id", run.run_id) == run.run_id, "Run identity differs")
    facts["run_id"] = run.run_id
    snapshot = service.state_store.load_snapshot(run.run_id)
    require(
        len(snapshot.tasks) <= 100 and len(snapshot.attempts) <= 100,
        "Run exceeds bounds",
    )
    persist(
        target / "history.json",
        {
            "run": run.model_dump(
                mode="json",
                include={
                    "run_id",
                    "status",
                    "created_at",
                    "completed_at",
                    "verifier_status",
                    "reviewer_status",
                },
            ),
            "tasks": [
                {
                    "id": digest(t.task_id.encode()),
                    "status": t.status.value,
                    "position": t.position,
                    "attempts": t.current_attempt_count,
                }
                for t in snapshot.tasks
            ],
            "attempts": [
                {
                    "task": digest(a.task_id.encode()),
                    **a.model_dump(
                        mode="json",
                        include={
                            "attempt_id",
                            "attempt_number",
                            "status",
                            "started_at",
                            "completed_at",
                            "error_category",
                        },
                    ),
                }
                for a in snapshot.attempts
            ],
        },
    )
    trace = service.resolve_trace(run.run_id)
    require(len(trace.spans) <= 4096, "Trace exceeds bounds")
    persist(
        target / "invocations.json",
        [
            {
                **s.model_dump(
                    mode="json",
                    include={
                        "span_id",
                        "invocation_id",
                        "span_type",
                        "sequence",
                        "status",
                        "started_at",
                        "ended_at",
                    },
                ),
                "task": digest(s.task_id.encode()) if s.task_id else None,
                "inputs": [r.sha256 for r in s.input_references],
                "outputs": [r.sha256 for r in s.output_references],
            }
            for s in trace.spans
        ],
    )
    if trace.completed_at is None:
        facts.update(trace="INTERRUPTED", replay="INCOMPATIBLE")
        persist(
            target / "trace.json",
            {
                "run_id": run.run_id,
                "trace_id": trace.trace_id,
                "integrity": "UNFINALIZED",
                "status": trace.status.value,
            },
        )
        raise ValueError("Unfinalized trace retained in private custody")
    verification = service.verify(run.run_id)
    require(
        verification.valid and not verification.protocol_drift,
        "Trace integrity or drift",
    )
    archive = private / "run.syndra-trace"
    manifest = service.export_trace(run.run_id, archive, include_source_content=False)
    persist(
        target / "trace.json",
        {
            "integrity": verification.model_dump(mode="json"),
            "manifest": manifest.model_dump(mode="json"),
            "archive_sha256": digest(archive.read_bytes()),
        },
    )
    facts["trace"] = "PASS"
    receipt = replay(archive, private / "offline")
    persist(target / "replay.json", receipt)
    facts["replay"] = receipt["status"]


def validate_capture(target: Path, facts):
    require(
        files(target) == json.loads((target / "inventory.json").read_bytes())
        and json.loads((target / "outcome.json").read_bytes()) == facts,
        "Stale live evidence inventory",
    )
    history = json.loads((target / "history.json").read_bytes())
    trace = json.loads((target / "trace.json").read_bytes())
    spans = json.loads((target / "invocations.json").read_bytes())
    receipt = json.loads((target / "replay.json").read_bytes())
    require(
        history["run"]["run_id"] == trace["integrity"]["run_id"] == facts["run_id"]
        and history["run"]["status"] == "succeeded"
        and history["tasks"]
        and history["attempts"]
        and spans
        and trace["integrity"]["valid"] is True
        and not trace["integrity"]["protocol_drift"]
        and facts["trace"] == "PASS"
        and receipt["network_calls"] == receipt["provider_calls"] == 0
        and receipt["status"] == facts["replay"] in {"PASS", "INCOMPATIBLE"},
        "Incomplete trace or replay evidence",
    )
