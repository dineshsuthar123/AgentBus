"""Offline recovery drill. Operates exclusively on a new or freshly cloned fixture."""

from __future__ import annotations

import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

from agentbus.execution.models import RunStatus
from agentbus.execution.state_store import StateStore, StateStoreError
from agentbus.security.redaction import safe_child_environment
from agentbus.trace import ContentAddressedStore

from .evidence import require
from .inventory import ROOT


def checkpoint(store, target, run_id):
    """Caller has stopped all writers. Every directory is private to this fixture."""
    target.mkdir()
    db = store.backup(target / "state.db")
    objects = store.database_path.parent / "trace-objects"
    if objects.is_dir():
        shutil.copytree(objects, target / "trace-objects")
        saved = ContentAddressedStore(target / "trace-objects")
        for entry in ContentAddressedStore(objects).list_metadata():
            require(
                saved.get(entry.sha256).data
                == ContentAddressedStore(objects).get(entry.sha256).data,
                "Mismatched trace object",
            )
    restored = StateStore(db)
    require(
        restored.get_run(run_id) == store.get_run(run_id)
        and restored.list_tool_approvals(run_id) == store.list_tool_approvals(run_id)
        and restored.list_tool_invocations(run_id)
        == store.list_tool_invocations(run_id)
        and restored.list_attempts(run_id, "step-1")
        == store.list_attempts(run_id, "step-1")
        and restored.list_events(run_id) == store.list_events(run_id),
        "Restored state differs",
    )
    review = restored.restore_review_id()
    require(review and not store.restore_review_id(), "Missing quarantine")
    try:
        restored.acknowledge_restore("stale-review")
    except StateStoreError:
        pass
    require(restored.restore_review_id() == review, "Stale review cleared quarantine")
    return restored


def drill(parent: Path, workspace: Path | None = None):
    # Reuse the existing deterministic verifier and exact approval fixture.
    fixture = runpy.run_path(str(ROOT / "tests/test_durable_cli_approval_e2e.py"))
    if workspace is None:
        workspace = fixture["_repository"](parent / "workspace")
    else:
        # Keep the upstream suite intact in a subtree. Its own root selects pytest, so
        # the exact Maven approval belongs to an explicit synthetic parent project.
        upstream = workspace
        workspace = parent / "approval-project"
        workspace.mkdir()
        shutil.copytree(
            upstream, workspace / "upstream", ignore=shutil.ignore_patterns(".git")
        )
        fixture["_git"](workspace, "init", "-q")
        for filename, value in (
            ("module.py", "VALUE = 1\n"),
            ("pom.xml", "<project></project>\n"),
        ):
            with (workspace / filename).open("x", encoding="utf-8") as stream:
                stream.write(value)
        with (workspace / ".git/info/exclude").open("a", encoding="utf-8") as stream:
            stream.write("\n.agentbus/\n")
        fixture["_git"](workspace, "add", "module.py", "pom.xml", "upstream")
        fixture["_git"](
            workspace,
            "-c",
            "user.name=Syndra",
            "-c",
            "user.email=offline@example.invalid",
            "commit",
            "-q",
            "-m",
            "Temporary approval fixture",
        )
    config = fixture["_config"](workspace)
    marker = parent / "offline-invocations"
    exe = fixture["_fake_maven"](parent / "bin", marker)
    env = {
        **safe_child_environment(),
        "AGENTBUS_PROVIDER": "deterministic",
        "AGENTBUS_DETERMINISTIC_PROFILE": "tool-source-patch",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(ROOT),
        "PATH": str(exe) + os.pathsep + os.environ["PATH"],
        "PYTHONIOENCODING": "utf-8",
    }

    def cli(*args):
        result = subprocess.run(
            [sys.executable, "-m", "agentbus.cli", *args],
            cwd=workspace,
            env=env,
            check=False,
            capture_output=True,
            timeout=120,
        )
        require(result.returncode == 0, "Offline drill CLI failed during " + args[0])
        return result.stdout.decode("utf-8").replace("\r\n", "\n")

    task = "Patch module.py once and verify it with the repository test command."
    run_id = fixture["_run_id"](
        cli(
            "run",
            "--config",
            str(config),
            "--workflow",
            "multi",
            "--provider",
            "deterministic",
            "--durable",
            "--max-steps",
            "2",
            task,
        )
    )
    state = workspace / ".agentbus"
    store = StateStore(state / "state.db")
    require(
        store.get_run(run_id).status == RunStatus.WAITING_FOR_APPROVAL
        and not marker.exists(),
        "Verifier crossed approval boundary",
    )
    (original,) = store.list_tool_approvals(run_id)
    cli(
        "approve",
        f"{run_id}:step-1",
        "--config",
        str(config),
        "--reason",
        "Exact synthetic verifier only",
    )
    (approved,) = store.list_tool_approvals(run_id)
    require(
        approved.request == original.request and approved.disposition == "approved",
        "Wrong approval",
    )
    backup = parent / "paused"
    checkpoint(store, backup, run_id)
    # Simulate recovery into the same bound workspace with all clients stopped.
    # Keep the original directory intact for comparison.
    state.rename(parent / "original")
    shutil.copytree(backup, state)
    shutil.copy2(parent / "original/config.toml", config)
    restored = StateStore(state / "state.db")
    require(
        not marker.exists()
        and (workspace / "module.py").read_text().strip() == "VALUE = 2",
        "Independent marker or candidate mismatch",
    )
    review_id = restored.restore_review_id()
    if not review_id:
        raise RuntimeError("Restored snapshot has no quarantine review identity")
    restored.acknowledge_restore(review_id)
    cli("resume", run_id, "--config", str(config))
    terminal = checkpoint(restored, parent / "terminal", run_id)
    record = terminal.get_run(run_id)
    calls = [
        x
        for x in terminal.list_tool_invocations(run_id)
        if x.tool_name == "test.execute"
    ]
    require(
        record.status == RunStatus.SUCCEEDED
        and marker.read_text().strip() == "1"
        and len(calls) == 1
        and record.verifier_status == "passed"
        and record.reviewer_status == "approved",
        "Unexpected terminal state or duplicate invocation",
    )
    require(
        terminal.get_run_trace(run_id) == restored.get_run_trace(run_id),
        "Terminal trace differs",
    )
    objects = ContentAddressedStore(parent / "terminal/trace-objects").list_metadata()
    require(objects, "Missing terminal trace objects")
    return {
        "task": task,
        "candidate_patch": fixture["_git"](
            workspace, "diff", "HEAD", "--", "module.py"
        ),
        "run": record.status.value,
        "verifier": record.verifier_status,
        "reviewer": "scripted " + record.reviewer_status,
        "trace_objects_verified": len(objects),
        "replay": "NOT_RUN",
        "attempts": len(terminal.list_attempts(run_id, "step-1")),
        "invocations": len(calls),
        "provider": "deterministic",
        "cost_usd": 0,
    }
