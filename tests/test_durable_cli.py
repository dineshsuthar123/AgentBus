import io
import sys
from types import SimpleNamespace

import pytest

from agentbus import main as main_module
from agentbus.config import AgentBusConfig
from agentbus.execution.engine import DurableExecutionEngine
from agentbus.execution.models import (
    ExecutionReport,
    GraphProgress,
    RunStatus,
)
from agentbus.execution.state_store import StateStore
from syndra import cli


def config(tmp_path):
    return AgentBusConfig(
        workspace_dir=str(tmp_path / "workspace"),
        runs_dir=str(tmp_path / "runs"),
        state_dir=str(tmp_path / "state"),
    )


def simple_plan(risk="low"):
    return {
        "goal": "CLI task",
        "steps": [
            {
                "id": "step-1",
                "title": "Implement",
                "description": "Implement task",
                "risk": risk,
            }
        ],
        "test_strategy": "Run tests",
        "done_criteria": ["Done"],
    }


def create_run(settings, *, run_id="run-1", risk="low"):
    store = StateStore(settings.state_database_path)
    engine = DurableExecutionEngine(store)
    engine.create_run(
        "CLI task",
        simple_plan(risk),
        model="fake-model",
        workspace=settings.workspace_dir,
        run_id=run_id,
    )
    return store, engine


def patch_config(monkeypatch, settings):
    monkeypatch.setattr(
        main_module,
        "resolve_configuration",
        lambda **_kwargs: SimpleNamespace(config=settings),
    )


@pytest.mark.parametrize("flags", [[], ["--details"]])
def test_cli_accepts_durable_new_run_and_prints_id_first(monkeypatch, capsys, tmp_path, flags):
    settings = config(tmp_path)
    patch_config(monkeypatch, settings)

    class FakeOrchestrator:
        def __init__(self, config, **kwargs):
            pass

        def create_durable_run(self, task):
            return "durable-123"

        def run_durable(self, run_id):
            assert "Run ID: durable-123" in capsys.readouterr().out
            return ExecutionReport(
                run_id=run_id,
                original_task="CLI task",
                status=RunStatus.SUCCEEDED,
                graph_progress=GraphProgress(
                    total=1,
                    succeeded=1,
                    failed=0,
                    blocked=0,
                    waiting_for_approval=0,
                    remaining=0,
                ),
            )

    monkeypatch.setattr(main_module, "MultiAgentOrchestrator", FakeOrchestrator)
    assert cli.main(["run", "--workflow", "multi", "--durable", *flags, "CLI task"]) == 0
    output = capsys.readouterr().out
    assert output.index("Run ID: durable-123") < output.index("Status: succeeded")
    assert ("Full file inventory (0 paths" in output) == bool(flags)
    assert ("Relevant changes (0)" in output) == (not flags)


def test_cli_list_runs_does_not_prompt_or_execute(monkeypatch, capsys, tmp_path):
    settings = config(tmp_path)
    create_run(settings)
    patch_config(monkeypatch, settings)
    monkeypatch.setattr(
        "builtins.input", lambda prompt: pytest.fail("list must not prompt")
    )
    monkeypatch.setattr(sys, "argv", ["agentbus.main", "--list-runs"])

    assert main_module.main() == 0
    output = capsys.readouterr().out
    assert "run-1" in output
    assert "pending" in output


@pytest.mark.parametrize("flags", [[], ["--details"]])
def test_cli_show_run_is_read_only_and_prints_status(monkeypatch, capsys, tmp_path, flags):
    settings = config(tmp_path)
    create_run(settings)
    patch_config(monkeypatch, settings)

    class MustNotConstruct:
        def __init__(self, *args, **kwargs):
            pytest.fail("show-run must not construct the orchestrator")

    monkeypatch.setattr(main_module, "MultiAgentOrchestrator", MustNotConstruct)
    monkeypatch.setattr(main_module, "ModelRouter", MustNotConstruct)
    monkeypatch.setattr(DurableExecutionEngine, "run_until_blocked", MustNotConstruct)
    assert cli.main(["show-run", "run-1", *flags]) == 0
    output = capsys.readouterr().out
    assert "Run ID: run-1" in output
    assert ("Full file inventory" in output) == bool(flags)
    assert "Status: pending" in output
    assert "Tasks: 0/1 succeeded" in output


def test_show_run_preserves_unicode_paths_on_legacy_console(monkeypatch, tmp_path):
    settings = config(tmp_path)
    patch_config(monkeypatch, settings)
    path = "syndra_\u8ba1\U0001f9ea.py"
    artifact = ".syndra/logs/\u0410.jsonl"
    store = StateStore(settings.state_database_path)
    engine = DurableExecutionEngine(store)
    engine.create_run(
        "CLI task", simple_plan(), model="fake-model", workspace=settings.workspace_dir,
        run_id="unicode",
        metadata={"artifact_hygiene": {
            "relevant_changed_files": [path],
            "commit_eligible_files": [path],
            "generated_artifacts": [artifact],
            "review_excluded_files": [artifact],
        }},
    )
    before = engine.get_report("unicode")
    raw = io.BytesIO()
    console = io.TextIOWrapper(raw, encoding="cp1252", errors="strict")
    monkeypatch.setattr(sys, "stdout", console)
    for flags in ([], ["--details"]):
        raw.seek(0)
        raw.truncate()
        assert cli.main(["show-run", "unicode", *flags]) == 0
        console.flush()
        output = raw.getvalue().decode("cp1252")
        assert r"syndra_\u8ba1\U0001f9ea.py" in output
        assert (r".syndra/logs/\u0410.jsonl" in output) == bool(flags)
    assert engine.get_report("unicode") == before


def test_execution_report_renders_safe_durable_diagnostics():
    report = ExecutionReport(
        run_id="diagnostic-run",
        original_task="Task",
        status=RunStatus.FAILED,
        graph_progress=GraphProgress(
            total=1,
            succeeded=0,
            failed=1,
            blocked=0,
            waiting_for_approval=0,
            remaining=0,
        ),
        workspace="C:/target",
        git_top_level="C:/target",
        changed_files=["calculator.py"],
        relevant_changed_files=["calculator.py"],
        generated_artifacts=["__pycache__/calculator.pyc"],
        ignored_files=[".pytest_cache"],
        commit_eligible_files=["calculator.py"],
        review_excluded_files=[".pytest_cache", "__pycache__/calculator.pyc"],
        verifier_artifact_suppression_active=True,
        reviewer_status="rejected",
        reviewer_summary="Tests need correction",
        reviewer_issues=[
            {"severity": "high", "message": "Missing edge case", "file": "calculator.py"}
        ],
        required_fixes=["Add the edge case"],
        task_failures=[
            {
                "task_id": "step-1",
                "category": "reviewer_rejection",
                "message": "Reviewer requested corrections.",
            }
        ],
        side_effects_persisted=True,
        cancellation={
            "requested": True,
            "requested_at": "2026-01-01T00:00:00Z",
            "reason": "Stop safely",
            "provider_cancellation_requested_at": "2026-01-01T00:00:01Z",
            "provider_names": ["deterministic"],
            "provider_cancellation_acknowledged_at": "2026-01-01T00:00:02Z",
            "active_non_interruptible_operations": ["verification-command"],
            "operations_completed_after_request": ["verification-command"],
            "tasks_prevented_from_starting": ["step-2"],
            "tasks_completed_after_request": ["step-1"],
            "scheduling_stopped_at": "2026-01-01T00:00:03Z",
            "cleanup_completed_at": "2026-01-01T00:00:04Z",
            "resume_eligible": False,
            "terminal_reason": "Cancelled safely.",
        },
    )

    output = main_module.render_execution_report(report)

    assert "Workspace: C:/target" in output
    assert "Detected Git top-level: C:/target" in output
    assert "Reviewer summary: Tests need correction" in output
    assert "Reviewer issue [high] (calculator.py): Missing edge case" in output
    assert "Required fix: Add the edge case" in output
    assert "Task failure: step-1 [reviewer_rejection]" in output
    assert "Status: failed" in output
    assert main_module._report_exit_code(report) == 1
    assert "Relevant changes (1):\n  calculator.py" in output
    assert "Files eligible for commit" not in output
    assert "Excluded from review: 2 (1 generated)" in output
    assert "Ignored by Git: 1" in output
    details = main_module.render_execution_report(report, details=True)
    assert "[changed, relevant, commit-eligible] calculator.py" in details
    assert "[generated, excluded from review] __pycache__/calculator.pyc" in details
    assert "[excluded from review, ignored by Git] .pytest_cache" in details
    assert "Status: failed" in details
    assert "Required fix: Add the edge case" in details
    assert "Verifier artifact suppression: active" in output
    assert "Filesystem rollback: not performed" in output
    assert "Provider cancellation signalled" in output
    assert "Provider cancellation acknowledged" in output
    assert "Active non-interruptible operations: verification-command" in output
    assert "Tasks prevented from starting: step-2" in output
    assert "Cancellation resume eligibility: unavailable" in output
    assert "Cancellation terminal reason: Cancelled safely." in output


def test_execution_report_distinguishes_task_and_tool_approvals():
    report = ExecutionReport(
        run_id="approval-diagnostic-run",
        original_task="Task",
        status=RunStatus.WAITING_FOR_APPROVAL,
        graph_progress=GraphProgress(
            total=2,
            succeeded=0,
            failed=0,
            blocked=0,
            waiting_for_approval=2,
            remaining=0,
        ),
        pending_approvals=["step-1", "step-2"],
        pending_approval_details=[
            {
                "approval_kind": "tool",
                "task_id": "step-1",
                "attempt_number": 1,
                "tool_name": "test.execute",
                "approval_id": "tool-approval-1",
                "capabilities": ["process.execute", "test.execute"],
                "safe_reason": "Repository-defined verification requires approval.",
            },
            {
                "approval_kind": "task",
                "task_id": "step-2",
                "approval_id": "approval-diagnostic-run:step-2",
                "risk": "high",
                "safe_reason": "High-risk task requires approval.",
            },
        ],
    )

    output = main_module.render_execution_report(report)

    assert "Status: waiting_for_approval" in output
    assert "2 awaiting approval" in output
    assert main_module._report_exit_code(report) == 0
    assert "Tool invocation approval pending: task=step-1 attempt=1" in output
    assert "tool=test.execute approval=tool-approval-1" in output
    assert "capabilities=process.execute, test.execute" in output
    assert "Task approval pending: task=step-2" in output
    assert "risk=high" in output
    assert "arguments" not in output


@pytest.mark.parametrize("flags", [[], ["--details"]])
def test_cli_resume_uses_persisted_workspace_without_prompt(monkeypatch, capsys, tmp_path, flags):
    settings = config(tmp_path)
    create_run(settings)
    patch_config(monkeypatch, settings)
    seen = {}

    class FakeOrchestrator:
        def __init__(self, config, state_store):
            seen["workspace"] = config.workspace_dir
            self.store = state_store

        def resume_durable(self, run_id):
            return DurableExecutionEngine(self.store).get_report(run_id)

    monkeypatch.setattr(main_module, "MultiAgentOrchestrator", FakeOrchestrator)
    monkeypatch.setattr(
        "builtins.input", lambda prompt: pytest.fail("resume must not prompt")
    )
    assert cli.main(["resume", "run-1", *flags]) == 0
    assert seen["workspace"] == settings.workspace_dir
    output = capsys.readouterr().out
    assert "Status: pending" in output
    assert ("Full file inventory" in output) == bool(flags)


def test_cli_resume_restores_persisted_provider_and_role_routes(
    monkeypatch,
    capsys,
    tmp_path,
):
    settings = config(tmp_path)
    store = StateStore(settings.state_database_path)
    DurableExecutionEngine(store).create_run(
        "CLI task",
        simple_plan(),
        model="coder-deployment",
        workspace=settings.workspace_dir,
        run_id="azure-run",
        metadata={
            "model_routing": {
                "provider": "azure",
                "fallback_provider": "ollama",
                "fallback_enabled": False,
                "routes": {
                    "default": {"model": "default-deployment"},
                    "planner": {"model": "planner-deployment"},
                    "coder": {"model": "coder-deployment"},
                    "reviewer": {"model": "reviewer-deployment"},
                },
            }
        },
    )
    patch_config(monkeypatch, settings)
    seen = {}

    class FakeOrchestrator:
        def __init__(self, config, state_store):
            seen["config"] = config
            self.store = state_store

        def resume_durable(self, run_id):
            return DurableExecutionEngine(self.store).get_report(run_id)

    monkeypatch.setattr(main_module, "MultiAgentOrchestrator", FakeOrchestrator)
    monkeypatch.setattr(sys, "argv", ["agentbus.main", "--resume", "azure-run"])

    assert main_module.main() == 0
    assert seen["config"].provider_name == "azure"
    assert seen["config"].resolve_model("planner") == "planner-deployment"
    assert seen["config"].resolve_model("coder") == "coder-deployment"
    assert "Status: pending" in capsys.readouterr().out


def test_cli_approve_and_reject_persist_decisions(monkeypatch, capsys, tmp_path):
    settings = config(tmp_path)
    store, engine = create_run(settings, run_id="approve-run", risk="high")
    engine.run_until_blocked("approve-run")
    patch_config(monkeypatch, settings)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "agentbus.main",
            "--approve",
            "approve-run:step-1",
            "--reason",
            "Reviewed",
        ],
    )

    assert main_module.main() == 0
    assert "Status: running" in capsys.readouterr().out
    assert store.latest_approval("approve-run", "step-1").reason == "Reviewed"

    _, reject_engine = create_run(settings, run_id="reject-run", risk="high")
    reject_engine.run_until_blocked("reject-run")
    monkeypatch.setattr(
        sys,
        "argv",
        ["agentbus.main", "--reject", "reject-run:step-1", "--reason", "Unsafe"],
    )

    assert main_module.main() == 1
    assert "Status: failed" in capsys.readouterr().out


def test_cli_cancel_run_prevents_resume(monkeypatch, capsys, tmp_path):
    settings = config(tmp_path)
    store, _ = create_run(settings)
    patch_config(monkeypatch, settings)
    monkeypatch.setattr(
        sys,
        "argv",
        ["agentbus.main", "--cancel-run", "run-1", "--reason", "Stop"],
    )

    assert main_module.main() == 0
    assert store.get_run("run-1").status == RunStatus.CANCELLED
    assert "Status: cancelled" in capsys.readouterr().out


def test_cli_rejects_conflicting_operations(monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        ["agentbus.main", "--resume", "run-1", "--list-runs"],
    )

    with pytest.raises(SystemExit) as captured:
        main_module.parse_args()

    assert captured.value.code == 2

def test_cli_rejects_durable_single_workflow(monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        ["agentbus.main", "--durable", "Task"],
    )

    with pytest.raises(SystemExit) as captured:
        main_module.parse_args()

    assert captured.value.code == 2


def test_large_artifact_inventory_is_compact_and_lossless():
    source = "tests/test_encoding.py"
    artifacts = [f".syndra/trace-objects/{i:064x}" for i in range(2000)]
    report = ExecutionReport(
        run_id="big", original_task="test", status=RunStatus.SUCCEEDED,
        graph_progress=GraphProgress(
            total=1, succeeded=1, failed=0, blocked=0, waiting_for_approval=0, remaining=0
        ),
        verifier_status="passed",
        reviewer_stage="final",
        reviewer_status="approved",
        reviewer_issues=[{"severity": "low", "message": "Good test coverage"}],
        changed_files=[source, *artifacts, source],
        relevant_changed_files=[source, source],
        commit_eligible_files=[source],
        generated_artifacts=[*artifacts, artifacts[0]],
        review_excluded_files=[*artifacts, artifacts[1]],
    )
    before = report.model_dump()
    summary = main_module.render_execution_report(report)
    assert len(summary) < 700
    assert "Relevant changes (1):\n  tests/test_encoding.py" in summary
    assert "Excluded from review: 2000 (2000 generated)" in summary
    assert "Ignored by Git: 0" in summary
    assert "syndra show-run big --details" in summary
    assert ".syndra" not in summary
    assert "Verifier: passed" in summary
    assert "Final reviewer: approved" in summary
    assert "Final reviewer issue [low]: Good test coverage" in summary

    details = main_module.render_execution_report(report, details=True)
    assert "Full file inventory (2001 paths, categories may overlap)" in details
    assert details.count(source) == 1
    assert [line for line in details.splitlines() if ".syndra" in line] == [
        f"  [changed, generated, excluded from review] {path}" for path in artifacts
    ]
    assert report.model_dump() == before


def test_large_change_preview_and_unclassified_changes():
    paths = [f"module{i:03}.py" for i in range(100)]
    report = ExecutionReport(
        run_id="many", original_task="edit", status=RunStatus.FAILED,
        graph_progress=GraphProgress(
            total=2, succeeded=0, failed=1, blocked=1, waiting_for_approval=0, remaining=0
        ),
        blocked_tasks=["dependent"],
        changed_files=[*paths, "legacy\nfile"],
        relevant_changed_files=paths,
    )
    summary = main_module.render_execution_report(report)
    assert "Status: failed" in summary and "Blocked tasks: dependent" in summary
    assert "Relevant changes (100)" in summary
    assert "... 90 more" in summary and paths[-1] not in summary
    assert "Files eligible for commit (0)" in summary
    assert "legacy\\nfile" in summary
    assert "syndra show-run many --details" in summary
    details = main_module.render_execution_report(report, details=True)
    assert all(path in details for path in paths)
