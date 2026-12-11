from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from agentbus.agents.coder import CoderAgent
from agentbus.config import AgentBusConfig
from agentbus.execution.cancellation_registry import CancellationRegistry
from agentbus.execution.engine import DurableExecutionEngine
from agentbus.execution.models import AttemptStatus, FailureCategory, RunStatus
from agentbus.execution.state_store import StateStore
from agentbus.git.repository import GitRepository
from agentbus.models.errors import ModelServiceUnavailableError
from agentbus.runtime.durable_workflow import MultiAgentTaskExecutor
from agentbus.runtime.schemas import RetryEvidence
from agentbus.runtime.verifier import Verifier
from agentbus.sandbox.platform import ExecutableCatalog
from agentbus.tools.git_tools import GitTools
from agentbus.tools.protocol import sha256_json
from agentbus.tools.runtime import build_managed_tool_runtime
from agentbus.trace import RuntimeTrace


PLAN = {
    "goal": "Repair one retained candidate",
    "steps": [
        {
            "id": "step-1",
            "title": "Repair value",
            "description": "Update value.txt until verification and review pass.",
            "risk": "low",
            "execution_kind": "implementation",
            "required_capabilities": ["filesystem.write"],
            "expected_outputs": ["value.txt"],
            "done_criteria": ["value.txt contains expected X"],
            "maximum_attempts": 2,
        }
    ],
    "test_strategy": "Use an offline deterministic verifier.",
    "done_criteria": ["The retained candidate passes review."],
}


RETRY_APPROVAL_PLAN = {
    "goal": "Repair one retained candidate and run verification",
    "steps": [
        {
            "id": "step-1",
            "title": "Repair and verify value",
            "description": "Update value.txt until verification and review pass.",
            "risk": "low",
            "execution_kind": "implementation",
            "required_capabilities": [
                "filesystem.write",
                "test.execute",
                "process.execute",
            ],
            "expected_outputs": ["value.txt"],
            "done_criteria": ["value.txt contains expected X"],
            "maximum_attempts": 2,
        }
    ],
    "test_strategy": "Use an approval-bound offline executable alias.",
    "done_criteria": ["The retained candidate passes review."],
}


def test_verifier_failure_feedback_survives_restart_and_repairs_retained_candidate(
    tmp_path: Path,
) -> None:
    workspace = _repository(tmp_path / "repo")
    state_path = tmp_path / "state.db"
    calls: list[dict] = []
    secret = "retry-feedback-secret-must-not-persist"
    diagnostic_padding = "bounded-diagnostic-" * 2_000
    _create_run(state_path, workspace, "verifier-retry")

    first = DurableExecutionEngine(
        StateStore(state_path),
        _executor(
            workspace,
            calls,
            failure="verifier",
            secret=secret,
            diagnostic_padding=diagnostic_padding,
        ),
    )
    first_report = first.execute_next("verifier-retry")
    first.close()

    assert first_report.status == RunStatus.RUNNING
    assert (workspace / "value.txt").read_text(encoding="utf-8") == "actual Y\n"

    second = DurableExecutionEngine(
        StateStore(state_path),
        _executor(
            workspace,
            calls,
            failure="verifier",
            secret=secret,
            diagnostic_padding=diagnostic_padding,
        ),
    )
    completed = second.execute_next("verifier-retry")
    second.close()

    store = StateStore(state_path)
    attempts = store.list_attempts("verifier-retry", "step-1")
    feedback = calls[1]["retry_feedback"]
    source_evidence = attempts[0].metadata["retry_evidence"]
    persisted_feedback = attempts[1].metadata["retry_feedback"]

    assert completed.status == RunStatus.WAITING_FOR_REVIEW
    assert (workspace / "value.txt").read_text(encoding="utf-8") == "expected X\n"
    assert feedback == persisted_feedback
    assert feedback["source_evidence"] == source_evidence
    assert feedback["source_evidence"]["failure_category"] == "verifier_failure"
    assert feedback["source_evidence"]["source_attempt_id"] == attempts[0].attempt_id
    assert feedback["destination_attempt_id"] == attempts[1].attempt_id
    assert feedback["destination_attempt_number"] == 2
    assert feedback["mutations_retained"] is True
    assert feedback["source_disposition"] == "retained_candidate"
    assert "expected X but got Y" in json.dumps(feedback)
    assert feedback["source_evidence"]["retained_changed_files"] == ["value.txt"]
    assert (
        feedback["active_candidate_identity_sha256"]
        == feedback["source_evidence"]["candidate_identity_sha256"]
    )
    assert secret not in json.dumps(feedback)
    assert secret.encode() not in state_path.read_bytes()
    diagnostics = feedback["source_evidence"]["diagnostics"]
    assert diagnostics["stdout_truncated"] is True
    assert diagnostics["stderr_truncated"] is True
    assert len(diagnostics["stdout"]) <= 8_192
    assert len(diagnostics["stderr"]) <= 8_192
    assert "diagnostic middle truncated" in diagnostics["stdout"]


def test_retryable_provider_failure_is_persisted_before_retry_construction(
    tmp_path: Path,
) -> None:
    workspace = _repository(tmp_path / "repo")
    state_path = tmp_path / "state.db"
    calls: list[dict] = []
    _create_run(state_path, workspace, "provider-retry")

    first = DurableExecutionEngine(
        StateStore(state_path),
        _executor(workspace, calls, failure="provider"),
    )
    first.execute_next("provider-retry")
    first.close()

    second = DurableExecutionEngine(
        StateStore(state_path),
        _executor(workspace, calls, failure="provider"),
    )
    completed = second.execute_next("provider-retry")
    second.close()

    attempts = StateStore(state_path).list_attempts("provider-retry", "step-1")
    feedback = calls[1]["retry_feedback"]
    assert completed.status == RunStatus.WAITING_FOR_REVIEW
    assert attempts[0].error_category == FailureCategory.MODEL_TRANSPORT_ERROR
    assert feedback["source_evidence"]["failure_category"] == (
        "model_transport_error"
    )
    assert feedback["source_evidence"]["diagnostics"]["kind"] == "model_provider"
    assert "service unavailable" in json.dumps(feedback).lower()


@pytest.mark.parametrize("legacy_evidence", [False, True])
def test_reviewer_rejection_feedback_reaches_retry_and_keeps_cumulative_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy_evidence: bool,
) -> None:
    workspace = _repository(tmp_path / "repo")
    state_path = tmp_path / "state.db"
    calls: list[dict] = []
    _create_run(state_path, workspace, "reviewer-retry")

    executor = _executor(workspace, calls, failure="reviewer")
    if legacy_evidence:
        build_evidence = executor._build_retry_evidence

        def build_legacy_evidence(context, result):
            path = workspace / ".syndra/recorded-before-upgrade.jsonl"
            path.parent.mkdir()
            path.write_text("{}\n", encoding="utf-8")
            captured = build_evidence(context, result)
            payload = captured.model_dump(mode="json", exclude={"evidence_sha256"})
            payload.update(
                schema_version=1,
                retained_changed_files=[".syndra/recorded-before-upgrade.jsonl", "value.txt"],
            )
            return RetryEvidence(**payload, evidence_sha256=sha256_json(payload))

        monkeypatch.setattr(executor, "_build_retry_evidence", build_legacy_evidence)
    first = DurableExecutionEngine(StateStore(state_path), executor)
    first.execute_next("reviewer-retry")
    first.close()
    if legacy_evidence:
        (workspace / ".syndra/created-after-upgrade.jsonl").write_text("{}\n", encoding="utf-8")

    second = DurableExecutionEngine(
        StateStore(state_path),
        _executor(workspace, calls, failure="reviewer"),
    )
    completed = second.execute_next("reviewer-retry")
    second.close()

    store = StateStore(state_path)
    attempts = store.list_attempts("reviewer-retry", "step-1")
    feedback = calls[1]["retry_feedback"]

    assert completed.status == RunStatus.WAITING_FOR_REVIEW
    assert (workspace / "value.txt").read_text(encoding="utf-8") == "reviewed final\n"
    assert feedback["source_evidence"]["failure_category"] == "reviewer_rejection"
    assert feedback["source_evidence"]["schema_version"] == (1 if legacy_evidence else 2)
    assert feedback["active_changed_files"] == ["value.txt"]
    assert "Replace draft with reviewed final" in json.dumps(feedback)
    hygiene = attempts[1].metadata["artifact_hygiene"]
    assert hygiene["review_files"] == ["value.txt"]
    if legacy_evidence:
        assert hygiene["changed_files"] == [
            ".syndra/created-after-upgrade.jsonl",
            ".syndra/recorded-before-upgrade.jsonl",
            "value.txt",
        ]
    assert attempts[1].metadata["repository_diff_scope"]["task_review"] == (
        "cumulative_task"
    )


def test_retry_feedback_rejects_unexpected_source_drift_before_coder_runs(
    tmp_path: Path,
) -> None:
    workspace = _repository(tmp_path / "repo")
    state_path = tmp_path / "state.db"
    calls: list[dict] = []
    _create_run(state_path, workspace, "drifted-retry")

    first = DurableExecutionEngine(
        StateStore(state_path),
        _executor(workspace, calls, failure="reviewer"),
    )
    first.execute_next("drifted-retry")
    first.close()

    (workspace / "value.txt").write_text("unexpected external drift\n", encoding="utf-8")
    second = DurableExecutionEngine(
        StateStore(state_path),
        _executor(workspace, calls, failure="reviewer"),
    )
    failed = second.execute_next("drifted-retry")
    second.close()

    attempts = StateStore(state_path).list_attempts("drifted-retry", "step-1")
    assert failed.status == RunStatus.FAILED
    assert len(calls) == 1
    assert attempts[1].error_category == FailureCategory.RESUMABILITY_FAILURE
    assert "retry evidence" in (attempts[1].error_message or "").lower()


@pytest.mark.parametrize("external_mutation", [None, "value.txt", "build/input.txt"])
def test_corrective_retry_binds_reviewed_source_in_an_external_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, external_mutation: str | None,
) -> None:
    workspace = _repository(tmp_path / "repo")
    assert not (workspace / ".gitignore").exists()
    (workspace / "test_existing.py").write_text(
        "def test_existing():\n    assert 1 + 1 == 2\n", encoding="utf-8",
    )
    (workspace / "build").mkdir()
    (workspace / "build/input.txt").write_text("tracked input\n", encoding="utf-8")
    _git(workspace, "add", "-f", "test_existing.py", "build/input.txt")
    _git(workspace, "commit", "-qm", "Add existing verification and a tracked build input")
    state_path = workspace / ".syndra/state.db"
    run_id = "external-reviewer-retry"
    _create_run(state_path, workspace, run_id)
    store = StateStore(state_path)
    runtime_trace = RuntimeTrace.open(
        store, run_id, object_root=workspace / ".syndra/trace-objects", workspace=workspace,
    )
    config = AgentBusConfig(
        provider_name="deterministic",
        workspace_dir=str(workspace),
        state_dir=str(workspace / ".syndra"),
        runs_dir=str(workspace / ".syndra/runs"),
        max_steps=3,
    )
    model = _NoOpThenRepairModel()
    repository = GitRepository(str(workspace))
    tool_runtime = build_managed_tool_runtime(
        workspace=workspace,
        state_store=store,
        executable_catalog=ExecutableCatalog({"python": sys.executable}),
    )
    output_capture = runtime_trace.capture_json_output
    at_evidence_capture: dict[str, str] = {}
    late_log = workspace / ".syndra/runs/late.jsonl"

    def capture_output(span, name, payload):
        if name == "task.execution-result" and not payload["succeeded"]:
            at_evidence_capture.update(repository.worktree_snapshot())
            late_log.parent.mkdir(parents=True, exist_ok=True)
            late_log.write_text('{"event":"retry evidence captured"}\n', encoding="utf-8")
            if external_mutation is not None:
                (workspace / external_mutation).write_text("external edit\n", encoding="utf-8")
        return output_capture(span, name, payload)

    monkeypatch.setattr(runtime_trace, "capture_json_output", capture_output)
    engine = DurableExecutionEngine(
        store,
        MultiAgentTaskExecutor(
            coder=CoderAgent(config=config, model=model),
            verifier=Verifier(
                config=config, command=["python", "-B", "-m", "pytest", "-p", "no:cacheprovider"],
            ),
            reviewer=_Reviewer(workspace, "reviewer"),
            git_tools=GitTools(str(workspace)),
            git_repository=repository,
            workspace=str(workspace),
            tool_runtime=tool_runtime,
            runtime_trace=runtime_trace,
        ),
        runtime_trace=runtime_trace,
    )
    try:
        first_report = engine.execute_next(run_id)
        first_attempt, = store.list_attempts(run_id, "step-1")
        assert first_attempt.metadata["verifier"]["passed"] is True
        assert first_attempt.metadata["task_review"]["approved"] is False
        assert first_attempt.metadata["artifact_hygiene"]["review_files"] == []
        assert len(model.prompts) == 1
        assert late_log.is_file()
        after_validation = repository.worktree_snapshot()
        assert any(
            path.startswith(".syndra/trace-objects/blobs/")
            for path in set(after_validation) - set(at_evidence_capture)
        )
        assert at_evidence_capture[".syndra/state.db"] != after_validation[".syndra/state.db"]
        if external_mutation is not None:
            assert first_report.status == RunStatus.FAILED
            assert first_attempt.error_category == FailureCategory.RESUMABILITY_FAILURE
            assert first_attempt.error_message == (
                "Persisted retry evidence no longer matches its failed candidate."
            )
            assert (workspace / external_mutation).read_text(encoding="utf-8") == "external edit\n"
            return

        assert first_report.status == RunStatus.RUNNING, first_attempt.error_message
        assert first_attempt.error_category == FailureCategory.REVIEWER_REJECTION
        evidence = first_attempt.metadata["retry_evidence"]
        assert evidence["retained_changed_files"] == []
        assert evidence["diagnostics"]["required_fixes"] == ["Replace draft with reviewed final"]
        (workspace / ".syndra/runs/between-attempts.jsonl").write_text("{}\n", encoding="utf-8")

        retry_report = engine.execute_next(run_id)
        source, retry = store.list_attempts(run_id, "step-1")
        assert retry_report.status == RunStatus.WAITING_FOR_REVIEW
        assert retry.status == AttemptStatus.SUCCEEDED
        assert retry.metadata["retry_feedback"]["source_evidence"] == source.metadata["retry_evidence"]
        assert retry.metadata["retry_feedback"]["active_changed_files"] == []
        assert retry.metadata["task_review"]["approved"] is True
        assert all("Replace draft with reviewed final" in prompt for prompt in model.prompts[1:])
        assert _git(workspace, "diff", "--name-only") == "value.txt"
        assert (workspace / "value.txt").read_text(encoding="utf-8") == "reviewed final\n"
    finally:
        engine.close()


class _NoOpThenRepairModel:
    def __init__(self) -> None:
        self.prompts: list[str] = []

    def generate_json(self, prompt: str, **kwargs) -> dict:
        assert "one JSON action per turn" in prompt
        self.prompts.append(prompt)
        if len(self.prompts) == 1:
            return {"action": "finish", "summary": "Inspected the existing coverage."}
        assert "Replace draft with reviewed final" in prompt
        if len(self.prompts) == 2:
            return _patch_action(
                expected="original", replacement="reviewed final", idempotency_key="repair-no-op",
            )
        return {"action": "finish", "summary": "Implemented the review correction."}


def test_retry_feedback_survives_coder_tool_approval_and_restart(
    tmp_path: Path,
) -> None:
    workspace = _repository(tmp_path / "repo")
    state_path = tmp_path / "state.db"
    run_id = "retry-approval"
    config = AgentBusConfig(
        provider_name="deterministic",
        workspace_dir=str(workspace),
        runs_dir=str(tmp_path / "runs"),
        state_dir=str(tmp_path / "state"),
        max_steps=3,
    )
    _RetryApprovalModel.actions = []
    _RetryApprovalModel.retry_prompts = []
    DurableExecutionEngine(StateStore(state_path)).create_run(
        "Repair the retained value candidate and verify it.",
        RETRY_APPROVAL_PLAN,
        model="offline-retry-approval-model",
        workspace=str(workspace),
        run_id=run_id,
    )

    def new_engine() -> tuple[DurableExecutionEngine, StateStore]:
        store = StateStore(state_path)
        cancellations = CancellationRegistry(store)
        runtime = build_managed_tool_runtime(
            workspace=workspace,
            state_store=store,
            cancellation_registry=cancellations,
            executable_catalog=ExecutableCatalog(
                {
                    "python": sys.executable,
                    "mvn": (
                        sys.executable,
                        "-c",
                        "print('BUILD SUCCESS')",
                    ),
                }
            ),
        )
        executor = MultiAgentTaskExecutor(
            coder=CoderAgent(config=config, model=_RetryApprovalModel()),
            verifier=_Verifier(workspace, "verifier", "", ""),
            reviewer=_Reviewer(workspace, "verifier"),
            git_tools=GitTools(str(workspace)),
            git_repository=GitRepository(str(workspace)),
            workspace=str(workspace),
            tool_runtime=runtime,
        )
        return (
            DurableExecutionEngine(
                store,
                executor,
                cancellation_registry=cancellations,
            ),
            store,
        )

    first_engine, first_store = new_engine()
    waiting = first_engine.run_until_blocked(run_id)
    attempts_at_pause = first_store.list_attempts(run_id, "step-1")

    assert waiting.status == RunStatus.WAITING_FOR_APPROVAL
    assert [attempt.attempt_number for attempt in attempts_at_pause] == [1, 2]
    assert attempts_at_pause[1].status == AttemptStatus.WAITING_FOR_APPROVAL
    assert attempts_at_pause[1].metadata["retry_feedback"][
        "source_evidence"
    ] == attempts_at_pause[0].metadata["retry_evidence"]
    assert attempts_at_pause[1].metadata["retry_feedback"][
        "mutations_retained"
    ] is True
    paused_attempt_id = attempts_at_pause[1].attempt_id
    first_engine.close()

    second_engine, second_store = new_engine()
    second_engine.approve_task(
        run_id,
        "step-1",
        "Approve the exact bounded offline Maven invocation.",
    )
    completed = second_engine.resume(run_id)
    attempts = second_store.list_attempts(run_id, "step-1")

    assert completed.status == RunStatus.SUCCEEDED
    assert attempts[1].attempt_id == paused_attempt_id
    assert attempts[1].status == AttemptStatus.SUCCEEDED
    assert attempts[1].metadata["retry_feedback"] == attempts_at_pause[1].metadata[
        "retry_feedback"
    ]
    assert (workspace / "value.txt").read_text(encoding="utf-8") == "expected X\n"
    assert _RetryApprovalModel.actions == [
        "write-failing-candidate",
        "finish-initial-attempt",
        "repair-retained-candidate",
        "verify-retained-candidate",
        "finish-retry",
    ]
    assert len(_RetryApprovalModel.retry_prompts) == 3
    assert all(
        "verifier_failure" in prompt
        and "expected X but got Y" in prompt
        and "Previous filesystem mutations remain present." in prompt
        for prompt in _RetryApprovalModel.retry_prompts
    )
    second_engine.close()


class _RetryApprovalModel:
    actions: list[str] = []
    retry_prompts: list[str] = []

    def generate_json(self, prompt: str, **kwargs) -> dict:
        history = prompt.split("Previous observations:", 1)[1].split(
            "Managed tool catalog:", 1
        )[0]
        is_retry = "Corrective retry context" in prompt
        if is_retry:
            type(self).retry_prompts.append(prompt)

        initial_patch_missing = (
            '"idempotency_key": "write-failing-candidate"' not in history
        )
        if not is_retry and initial_patch_missing:
            action = _patch_action(
                expected="original",
                replacement="actual Y",
                idempotency_key="write-failing-candidate",
            )
        elif not is_retry:
            action = {
                "action": "finish",
                "summary": "Initial candidate is ready for verification.",
            }
        elif '"idempotency_key": "repair-retained-candidate"' not in history:
            action = _patch_action(
                expected="actual Y",
                replacement="expected X",
                idempotency_key="repair-retained-candidate",
            )
        elif '"idempotency_key": "verify-retained-candidate"' not in history:
            action = {
                "action": "tool_call",
                "tool_call": {
                    "tool_name": "test.execute",
                    "arguments": {
                        "executable": "mvn",
                        "arguments": ["test"],
                        "working_directory": ".",
                    },
                    "expected_capabilities": [
                        "test.execute",
                        "process.execute",
                    ],
                    "idempotency_key": "verify-retained-candidate",
                },
            }
        else:
            action = {
                "action": "finish",
                "summary": "The retained candidate was repaired and verified.",
            }

        call = action.get("tool_call")
        if isinstance(call, dict):
            key = str(call["idempotency_key"])
        elif is_retry:
            key = "finish-retry"
        else:
            key = "finish-initial-attempt"
        type(self).actions.append(key)
        return action


def _patch_action(
    *,
    expected: str,
    replacement: str,
    idempotency_key: str,
) -> dict:
    return {
        "action": "tool_call",
        "tool_call": {
            "tool_name": "filesystem.patch",
            "arguments": {
                "path": "value.txt",
                "expected": expected,
                "replacement": replacement,
                "expected_occurrences": 1,
            },
            "expected_capabilities": ["filesystem.write"],
            "idempotency_key": idempotency_key,
        },
    }


class _Coder:
    def __init__(self, workspace: Path, calls: list[dict], failure: str) -> None:
        self.workspace = workspace
        self.calls = calls
        self.failure = failure

    def execute(self, **kwargs) -> str:
        self.calls.append(kwargs)
        attempt = int(kwargs["attempt_number"])
        feedback = kwargs.get("retry_feedback")
        if self.failure == "provider" and attempt == 1:
            raise ModelServiceUnavailableError(
                "Offline provider service unavailable.",
                provider="deterministic",
                model="fake-coder",
                request_id="safe-request-id",
            )
        if attempt == 1:
            value = "actual Y\n" if self.failure == "verifier" else "draft\n"
            (self.workspace / "value.txt").write_text(value, encoding="utf-8")
        elif self.failure == "verifier" and "expected X but got Y" in json.dumps(
            feedback
        ):
            (self.workspace / "value.txt").write_text("expected X\n", encoding="utf-8")
        elif self.failure == "reviewer" and (
            "Replace draft with reviewed final" in json.dumps(feedback)
        ):
            (self.workspace / "value.txt").write_text(
                "reviewed final\n", encoding="utf-8"
            )
        return f"coder attempt {attempt} complete"


class _Verifier:
    def __init__(
        self,
        workspace: Path,
        failure: str,
        secret: str,
        diagnostic_padding: str,
    ) -> None:
        self.workspace = workspace
        self.failure = failure
        self.secret = secret
        self.diagnostic_padding = diagnostic_padding

    def verify(self, **kwargs) -> dict:
        value = (self.workspace / "value.txt").read_text(encoding="utf-8")
        passed = self.failure != "verifier" or value == "expected X\n"
        stdout = (
            "verification passed"
            if passed
            else (
                f"test_value FAILED: expected X but got Y\n"
                f"api_key={self.secret}\n{self.diagnostic_padding}"
            )
        )
        stderr = (
            ""
            if passed
            else (
                "AssertionError: expected X but got Y\n"
                f"{self.diagnostic_padding}"
            )
        )
        return {
            "passed": passed,
            "status": "passed" if passed else "failed",
            "command": ["offline", "verify"],
            "exit_code": 0 if passed else 1,
            "stdout": stdout,
            "stderr": stderr,
            "output": "\n".join(item for item in (stdout, stderr) if item),
            "reason": "offline deterministic verifier",
        }


class _Reviewer:
    def __init__(self, workspace: Path, failure: str) -> None:
        self.workspace = workspace
        self.failure = failure

    def review_task(self, **kwargs) -> dict:
        value = (self.workspace / "value.txt").read_text(encoding="utf-8")
        approved = self.failure != "reviewer" or value == "reviewed final\n"
        return {
            "approved": approved,
            "issues": [] if approved else [{"message": "Draft remains incomplete"}],
            "summary": "approved" if approved else "The draft needs one correction.",
            "required_fixes": (
                [] if approved else ["Replace draft with reviewed final"]
            ),
        }


def _executor(
    workspace: Path,
    calls: list[dict],
    *,
    failure: str,
    secret: str = "",
    diagnostic_padding: str = "",
) -> MultiAgentTaskExecutor:
    return MultiAgentTaskExecutor(
        coder=_Coder(workspace, calls, failure),
        verifier=_Verifier(workspace, failure, secret, diagnostic_padding),
        reviewer=_Reviewer(workspace, failure),
        git_tools=GitTools(str(workspace)),
        git_repository=GitRepository(str(workspace)),
        workspace=str(workspace),
    )


def _create_run(state_path: Path, workspace: Path, run_id: str) -> None:
    DurableExecutionEngine(StateStore(state_path)).create_run(
        "Repair the retained value candidate.",
        PLAN,
        model="offline-fake",
        workspace=str(workspace),
        run_id=run_id,
        metadata={"final_review": {"required": True, "status": "pending"}},
    )


def _repository(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.name", "AgentBus Tests")
    _git(path, "config", "user.email", "agentbus@example.invalid")
    (path / "value.txt").write_text("original\n", encoding="utf-8")
    _git(path, "add", "value.txt")
    _git(path, "commit", "-q", "-m", "test: initialize retry fixture")
    return path.resolve()


def _git(path: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", *arguments],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
        shell=False,
    ).stdout.strip()
