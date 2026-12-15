from __future__ import annotations

import logging
import os
import threading
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from agentbus.config import AgentBusConfig
from agentbus.control.authentication import safe_error_message
from agentbus.control.errors import (
    ControlPlaneConflictError,
    ControlPlaneForbiddenError,
    ControlPlaneNotFoundError,
    ControlPlaneUnavailableError,
)
from agentbus.control.models import (
    CancelResponse,
    ResumeResponse,
    RunAcceptedResponse,
    RunCreateRequest,
)
from agentbus.control.services import WorkspaceService, cancellation_lifecycle
from agentbus.control.submissions import (
    Authorize, accepted, context_digest, embedded_caller, submission_identity,
)
from agentbus.execution.cancellation import (
    CancellationRequested,
    CancellationState,
)
from agentbus.execution.engine import DurableExecutionEngine
from agentbus.execution.cancellation_registry import CancellationRegistry
from agentbus.execution.models import (
    AttemptStatus,
    FailureCategory,
    RunRecord,
    RunStatus,
    TaskSpec,
    TaskStatus,
    utc_now,
)
from agentbus.execution.state_store import (
    RunNotFoundError, StateStore, StateStoreError, SubmissionIdentity,
)
from agentbus.git.repository import GitRepository, GitRepositoryError
from agentbus.memory.run_log import RunLogger
from agentbus.models.errors import ModelCancellationError
from agentbus.runtime.loop import AgentLoop, ManagedToolApprovalRequired
from agentbus.runtime.intelligence import load_repository_intelligence_source
from agentbus.runtime.orchestrator import MultiAgentOrchestrator
from agentbus.tools.protocol import ToolResourceBudget
from agentbus.tools.runtime import build_managed_tool_runtime


_LOGGER = logging.getLogger(__name__)


class RunBackend(Protocol):
    def prepare(self, run_id: str) -> None: ...

    def execute_new(self, request: RunCreateRequest, run_id: str) -> None: ...

    def resume(self, run_id: str) -> None: ...

    def cancel(self, run_id: str, reason: str | None = None) -> RunStatus: ...

    def workspace_for(self, run_id: str) -> str: ...

    def finalize_cancellation(self, run_id: str) -> RunStatus: ...

    def cancellation_state(self, run_id: str) -> CancellationState: ...


@dataclass
class ActiveRun:
    run_id: str
    workspace: str
    created_at: datetime
    future: Future[None]
    operation: str


class AgentBusRunBackend:
    def __init__(
        self,
        config: AgentBusConfig,
        store: StateStore | None = None,
        *,
        reconcile_interrupted: bool = False,
    ):
        self.base_config = config
        self.store = store or StateStore(config.state_database_path)
        self.cancellations = CancellationRegistry(self.store)
        self.reconciled_submissions = (
            tuple(self._reconcile_interrupted_submissions())
            if reconcile_interrupted and self.store.restore_review_id() is None
            else ()
        )

    def prepare(self, run_id: str) -> None:
        self.cancellations.prepare(run_id)

    def prepare_submission(
        self,
        request: RunCreateRequest,
        run_id: str,
    ) -> None:
        if request.submission_key is not None:
            raise ControlPlaneConflictError("A keyed submission requires an atomic reservation.")
        self.prepare(run_id)
        if request.durable:
            self.store.create_run(self._provisional_run(request, run_id))
            self.cancellations.synchronize(run_id)

    def control_context(self, authorize: Authorize, run_id: str | None = None) -> str:
        digest = context_digest(self.base_config, self.store.database_path, authorize())
        self.store.check_control_context(digest, run_id)
        return digest

    def reserve(self, request: RunCreateRequest, run_id: str,
                identity: SubmissionIdentity) -> tuple[RunRecord, bool]:
        run, created = self.store.reserve_submission(
            identity, self._provisional_run(request, run_id)
        )
        if created:
            self.prepare(run_id)
            self.cancellations.synchronize(run_id)
        return run, created

    def _provisional_run(self, request: RunCreateRequest, run_id: str) -> RunRecord:
        config = self._config_for(request)
        return RunRecord(
            run_id=run_id,
            original_task=request.task,
            workflow_type=request.workflow,
            model=config.resolve_model("coder"),
            workspace=str(config.workspace_path),
            graph_data={"version": 1, "tasks": []},
            metadata={
                "control_request": request.model_dump(
                    mode="json",
                    exclude={"metadata", "submission_key"},
                ),
                "model_routing": config.safe_model_summary(),
                "control_submission": {
                    "durable": request.durable,
                    "state": "planning",
                },
            },
        )

    def execute_new(self, request: RunCreateRequest, run_id: str) -> None:
        config = self._config_for(request)
        if request.durable:
            try:
                orchestrator = self._orchestrator(config, request, run_id)
                orchestrator.create_durable_run(request.task, run_id=run_id)
            except (CancellationRequested, ModelCancellationError):
                self._persist_preplanning_cancellation(
                    config,
                    request,
                    run_id,
                )
                return
            except Exception as exc:
                self._fail_planning_submission(
                    run_id,
                    safe_error_message(exc),
                    event_type="durable_planning_failed",
                )
                raise
            orchestrator.run_durable(run_id)
            return
        self._execute_persisted_non_durable(config, request, run_id)

    def resume(self, run_id: str) -> None:
        run = self.store.get_run(run_id)
        self.cancellations.recover(run_id)
        config = self._config_for_persisted_run(run)
        MultiAgentOrchestrator(
            config=config,
            state_store=self.store,
            logger=RunLogger(log_dir=config.runs_path, run_id=run_id),
            cancellation_registry=self.cancellations,
            intelligence_source=self._intelligence_source(config),
        ).resume_durable(run_id)

    def _config_for_persisted_run(self, run: RunRecord) -> AgentBusConfig:
        parallel = run.metadata.get("parallel_execution", {})
        routing = run.metadata.get("model_routing", {})
        deterministic = (
            routing.get("deterministic", {}) if isinstance(routing, dict) else {}
        )
        if not isinstance(deterministic, dict):
            deterministic = {}
        return self.base_config.with_overrides(
            workspace_dir=run.workspace,
            state_dir=str(self.base_config.state_directory_path),
            state_db=str(self.base_config.state_database_path),
            runs_dir=str(self.base_config.runs_path),
            provider_name=(
                routing.get("provider")
                if isinstance(routing, dict) and routing.get("provider")
                else None
            ),
            fallback_provider_name=(
                routing.get("fallback_provider")
                if isinstance(routing, dict) and routing.get("fallback_provider")
                else None
            ),
            enable_provider_fallback=(
                bool(routing.get("fallback_enabled"))
                if isinstance(routing, dict) and "fallback_enabled" in routing
                else None
            ),
            deterministic_profile=deterministic.get("profile"),
            deterministic_latency_seconds=deterministic.get("latency_seconds"),
            deterministic_latency_roles=(
                tuple(deterministic["latency_roles"])
                if isinstance(deterministic.get("latency_roles"), list)
                else None
            ),
            deterministic_failure_kind=deterministic.get("failure_kind"),
            deterministic_failure_calls=(
                tuple(deterministic["failure_calls"])
                if isinstance(deterministic.get("failure_calls"), list)
                else None
            ),
            deterministic_failure_roles=(
                tuple(deterministic["failure_roles"])
                if isinstance(deterministic.get("failure_roles"), list)
                else None
            ),
            parallel_execution=bool(
                isinstance(parallel, dict) and parallel.get("enabled")
            ),
            max_workers=(
                int(parallel.get("max_workers", 1))
                if isinstance(parallel, dict)
                else 1
            ),
            keep_worktrees=(
                bool(parallel.get("keep_worktrees", True))
                if isinstance(parallel, dict)
                else True
            ),
            tool_resource_budget=self._persisted_tool_budget(run.metadata),
        )

    def cancel(self, run_id: str, reason: str | None = None) -> RunStatus:
        try:
            return DurableExecutionEngine(
                self.store,
                logger=RunLogger(
                    log_dir=self.base_config.runs_path,
                    run_id=run_id,
                ),
                cancellation_registry=self.cancellations,
            ).request_cancellation(run_id, reason).status
        except RunNotFoundError:
            if run_id not in self.cancellations.run_ids:
                raise
            self.cancellations.get(run_id).request(reason or "Cancelled by user.")
            return RunStatus.PENDING

    def finalize_cancellation(self, run_id: str) -> RunStatus:
        return DurableExecutionEngine(
            self.store,
            logger=RunLogger(log_dir=self.base_config.runs_path, run_id=run_id),
            cancellation_registry=self.cancellations,
        ).finalize_cancellation(run_id).status

    def cancellation_state(self, run_id: str) -> CancellationState:
        if run_id in self.cancellations.run_ids:
            return self.cancellations.get(run_id).snapshot()
        return self.store.get_cancellation_state(run_id)

    def shutdown(self) -> None:
        self.cancellations.shutdown()

    def record_operation_failure(self, run_id: str, operation: str, error_type: str) -> None:
        self.store.record_event(run_id, "control_operation_failed", {
            "operation": operation, "error_type": error_type,
        })

    def workspace_for(self, run_id: str) -> str:
        return self.store.get_run(run_id).workspace

    def _config_for(self, request: RunCreateRequest) -> AgentBusConfig:
        return self.base_config.with_overrides(
            workspace_dir=request.workspace,
            state_dir=str(self.base_config.state_directory_path),
            state_db=str(self.base_config.state_database_path),
            runs_dir=str(self.base_config.runs_path),
            provider_name=request.provider,
            fallback_provider_name=request.fallback_provider,
            enable_provider_fallback=request.fallback_enabled,
            planner_model=request.role_models.planner,
            coder_model=request.role_models.coder,
            reviewer_model=request.role_models.reviewer,
            summarizer_model=request.role_models.summarizer,
            deterministic_profile=request.deterministic.profile,
            deterministic_latency_seconds=request.deterministic.latency_seconds,
            deterministic_latency_roles=tuple(request.deterministic.latency_roles),
            deterministic_failure_kind=request.deterministic.failure_kind,
            deterministic_failure_calls=tuple(request.deterministic.failure_calls),
            deterministic_failure_roles=tuple(request.deterministic.failure_roles),
            tool_resource_budget=request.tool_budget,
            parallel_execution=request.parallel,
            max_workers=request.max_workers,
            keep_worktrees=request.keep_worktrees,
        )

    def _persisted_tool_budget(self, metadata: dict) -> ToolResourceBudget:
        tool_runtime = metadata.get("tool_runtime", {})
        if not isinstance(tool_runtime, dict):
            return self.base_config.tool_resource_budget
        resource_budget = tool_runtime.get("resource_budget")
        if not isinstance(resource_budget, dict):
            return self.base_config.tool_resource_budget
        return ToolResourceBudget.model_validate(resource_budget)

    def _orchestrator(
        self,
        config: AgentBusConfig,
        request: RunCreateRequest,
        run_id: str,
    ) -> MultiAgentOrchestrator:
        return MultiAgentOrchestrator(
            config=config,
            state_store=self.store,
            logger=RunLogger(log_dir=config.runs_path, run_id=run_id),
            commit_changes=request.commit_changes,
            open_pr=request.create_pr,
            cancellation=self.cancellations.get(run_id),
            cancellation_registry=self.cancellations,
            intelligence_source=self._intelligence_source(config),
        )

    @staticmethod
    def _intelligence_source(config: AgentBusConfig):
        return load_repository_intelligence_source(
            config.workspace_path,
            config.state_database_path.parent / "repository-index.sqlite3",
        )

    def _execute_persisted_non_durable(
        self,
        config: AgentBusConfig,
        request: RunCreateRequest,
        run_id: str,
    ) -> None:
        task = TaskSpec(
            task_id="run-task",
            title="Execute requested task",
            description=request.task,
            assigned_role="coder",
            maximum_attempts=max(1, request.retry_limit + 1),
            metadata={"control_plane": True},
        )
        run = RunRecord(
            run_id=run_id,
            original_task=request.task,
            workflow_type=request.workflow,
            model=config.resolve_model("coder"),
            workspace=str(config.workspace_path),
            metadata={
                "control_request": request.model_dump(
                    mode="json",
                    exclude={"metadata", "submission_key"},
                ),
                "model_routing": config.safe_model_summary(),
                "tool_runtime": {
                    "resource_budget": config.tool_resource_budget.model_dump(
                        mode="json"
                    ),
                },
            },
        )
        if request.submission_key is None:
            self.store.create_run_with_tasks(run, [task])
        else:
            self.store.finalize_provisional_run(run, [task])
        self.cancellations.synchronize(run_id)
        cancellation = self.cancellations.get(run_id)
        if cancellation.is_requested:
            DurableExecutionEngine(
                self.store,
                cancellation_registry=self.cancellations,
            ).finalize_cancellation(run_id)
            return
        self.store.update_run_status(
            run_id,
            RunStatus.RUNNING,
            event_type="run_started",
        )
        self.store.update_task_status(run_id, task.task_id, TaskStatus.READY)
        self.store.update_task_status(run_id, task.task_id, TaskStatus.RUNNING)
        attempt = self.store.create_attempt(run_id, task.task_id)
        try:
            if request.workflow == "single":
                with build_managed_tool_runtime(
                    workspace=config.workspace_path,
                    state_store=self.store,
                    cancellation_registry=self.cancellations,
                    mcp_server_configs=config.mcp_server_configs,
                    mcp_run_id=run_id,
                ) as tool_runtime:
                    summary = AgentLoop(
                        config=config,
                        cancellation=cancellation,
                        tool_runtime=tool_runtime,
                        state_store=self.store,
                        cancellation_registry=self.cancellations,
                        run_id=run_id,
                        task_id=task.task_id,
                        attempt_id=attempt.attempt_id,
                        attempt_number=attempt.attempt_number,
                    ).run(request.task)
                approved = True
                verifier_status = None
                reviewer_status = None
                changed_files = self._changed_files(config.workspace_path)
            else:
                result = self._orchestrator(config, request, run_id).run(request.task)
                summary = result.final_summary
                approved = result.approved
                verifier_status = (
                    "passed" if result.verifier_result.get("passed") else "failed"
                )
                reviewer_status = "approved" if result.approved else "rejected"
                changed_files = result.changed_files
            self.store.complete_attempt(
                attempt.attempt_id,
                AttemptStatus.SUCCEEDED if approved else AttemptStatus.FAILED,
                error_category=(
                    None if approved else FailureCategory.REVIEWER_REJECTION
                ),
                error_message=None if approved else summary,
                observation_summary=summary,
            )
            self.store.update_task_status(
                run_id,
                task.task_id,
                TaskStatus.SUCCEEDED if approved else TaskStatus.FAILED,
                event_type="task_succeeded" if approved else "task_failed",
            )
            self.store.update_run_details(
                run_id,
                verifier_status=verifier_status,
                reviewer_status=reviewer_status,
                changed_files=changed_files,
                event_type="run_observed",
            )
            self.store.update_run_status(
                run_id,
                RunStatus.SUCCEEDED if approved else RunStatus.FAILED,
                failure_reason=None if approved else summary,
                event_type="run_succeeded" if approved else "run_failed",
            )
        except ManagedToolApprovalRequired as exc:
            pending = {
                "approval_id": exc.approval_id,
                "invocation_id": exc.invocation_id,
                "tool_name": exc.tool_name,
            }
            if exc.continuation is None:
                self.store.fail_attempt_resumability(
                    attempt.attempt_id,
                    "Tool approval pause omitted its bounded loop continuation.",
                )
            else:
                self.store.suspend_attempt_for_tool_approval(
                    attempt.attempt_id,
                    metadata={
                        "_agentbus": {
                            "tool_approval_pending": pending,
                            "loop_continuation": exc.continuation.model_dump(
                                mode="json"
                            ),
                        }
                    },
                    approval_id=exc.approval_id,
                    invocation_id=exc.invocation_id,
                    tool_name=exc.tool_name,
                    observation_summary=str(exc),
                )
        except (CancellationRequested, ModelCancellationError):
            changed_files = self._changed_files(config.workspace_path)
            if changed_files:
                self.store.update_run_details(
                    run_id,
                    changed_files=changed_files,
                    event_type="cancelled_run_side_effects_observed",
                )
            DurableExecutionEngine(
                self.store,
                cancellation_registry=self.cancellations,
            ).finalize_cancellation(run_id)
        except Exception as exc:
            message = safe_error_message(exc)
            self.store.complete_attempt(
                attempt.attempt_id,
                AttemptStatus.FAILED,
                error_category=FailureCategory.UNKNOWN,
                error_message=message,
            )
            self.store.update_task_status(
                run_id,
                task.task_id,
                TaskStatus.FAILED,
                event_type="task_failed",
                event_payload={"error": message},
            )
            self.store.update_run_status(
                run_id,
                RunStatus.FAILED,
                failure_reason=message,
                event_type="run_failed",
            )
            raise

    def _persist_preplanning_cancellation(
        self,
        config: AgentBusConfig,
        request: RunCreateRequest,
        run_id: str,
    ) -> None:
        plan = {
            "goal": request.task,
            "steps": [
                {
                    "id": "planning",
                    "title": "Plan requested work",
                    "description": "Planning stopped after cancellation was requested.",
                    "risk": "low",
                    "maximum_attempts": 1,
                    "expected_outputs": [],
                    "done_criteria": [],
                }
            ],
            "test_strategy": "Not started because cancellation was requested.",
            "done_criteria": [],
        }
        engine = DurableExecutionEngine(
            self.store,
            cancellation_registry=self.cancellations,
        )
        engine.create_run(
            request.task,
            plan,
            workflow_type=request.workflow,
            model=config.resolve_model("coder"),
            workspace=str(config.workspace_path),
            metadata={
                "control_request": request.model_dump(
                    mode="json",
                    exclude={"metadata", "submission_key"},
                ),
                "model_routing": config.safe_model_summary(),
                "cancelled_before_planning_completed": True,
            },
            run_id=run_id,
        )
        engine.finalize_cancellation(run_id)

    def _reconcile_interrupted_submissions(self) -> list[str]:
        reconciled: list[str] = []
        cursor = None
        while True:
            page, cursor = self.store.page_runs(
                status=RunStatus.PENDING.value, limit=100, cursor=cursor,
            )
            for run in page:
                submission = run.metadata.get("control_submission")
                if isinstance(submission, dict) and submission.get("state") == "planning":
                    self._fail_planning_submission(
                        run.run_id,
                        "Planning was interrupted by a daemon restart and was not rerun.",
                        event_type="durable_planning_restart_reconciled",
                    )
                    reconciled.append(run.run_id)
            if cursor is None:
                break
        return reconciled

    def _fail_planning_submission(
        self,
        run_id: str,
        reason: str,
        *,
        event_type: str,
    ) -> None:
        try:
            run = self.store.get_run(run_id)
        except RunNotFoundError:
            return
        submission = run.metadata.get("control_submission")
        if (
            run.status != RunStatus.PENDING
            or not isinstance(submission, dict)
            or submission.get("state") != "planning"
        ):
            return
        self.store.update_run_status(
            run_id,
            RunStatus.FAILED,
            failure_reason=reason,
            event_type=event_type,
            event_payload={
                "failure_category": "interrupted_planning",
                "automatic_retry_allowed": False,
            },
        )

    @staticmethod
    def _changed_files(workspace: Path) -> list[str]:
        try:
            return GitRepository(str(workspace)).changed_files()
        except GitRepositoryError:
            return []


class BackgroundRunSupervisor:
    def __init__(
        self,
        backend: RunBackend,
        *,
        workspace_service: WorkspaceService | None = None,
        max_background_runs: int = 4,
    ):
        if max_background_runs < 1 or max_background_runs > 32:
            raise ValueError("max_background_runs must be between 1 and 32")
        self.backend = backend
        self.workspace_service = workspace_service or WorkspaceService()
        self._executor = ThreadPoolExecutor(
            max_workers=max_background_runs,
            thread_name_prefix="syndra-control",
        )
        self._active: dict[str, ActiveRun] = {}
        self._workspace_owners: dict[str, str] = {}
        self._lock = threading.RLock()
        self._closed = False
        self._max_background_runs = max_background_runs

    def submit(self, request: RunCreateRequest, *,
               authorize: Authorize = embedded_caller) -> RunAcceptedResponse:
        return self._submit(request, authorize, resolve_only=False)

    def resolve_submission(self, request: RunCreateRequest, *,
                           authorize: Authorize = embedded_caller) -> RunAcceptedResponse:
        if request.submission_key is None:
            raise ControlPlaneConflictError("Submission reconciliation requires a key.")
        return self._submit(request, authorize, resolve_only=True)

    def _authorize(self, authorize: Authorize, run_id: str | None = None) -> str:
        if isinstance(self.backend, AgentBusRunBackend):
            return self.backend.control_context(authorize, run_id)
        return authorize()

    def _dispatch(self, run_id: str, request: RunCreateRequest | None,
                  authorize: Authorize, context: str) -> None:
        try:
            if self._authorize(authorize, run_id) != context:
                raise ControlPlaneForbiddenError("Submission authority changed before dispatch.")
        except Exception:
            if request is not None and isinstance(self.backend, AgentBusRunBackend):
                self.backend._fail_planning_submission(
                    run_id, "Dispatch authorization could not be confirmed.",
                    event_type="control_dispatch_blocked",
                )
            raise
        if request is None:
            self.backend.resume(run_id)
        else:
            self.backend.execute_new(request, run_id)

    def _submit(self, request: RunCreateRequest, authorize: Authorize, *,
                resolve_only: bool) -> RunAcceptedResponse:
        with self._lock:
            self._ensure_open()
        workspace = self.workspace_service.validate(
            request=self._workspace_request(request)
        )
        if not workspace.valid:
            raise ControlPlaneConflictError(
                workspace.message or "The selected workspace is invalid."
            )
        run_id = uuid.uuid4().hex
        created_at = utc_now()
        prepared_request = request.model_copy(
            update={"workspace": workspace.workspace}, deep=True,
        )
        with self._lock:
            self._ensure_open()
            context = self._authorize(authorize)
            identity = None
            if prepared_request.submission_key is not None:
                if not isinstance(self.backend, AgentBusRunBackend):
                    raise ControlPlaneUnavailableError("Persistent submissions are unavailable.")
                identity = submission_identity(
                    prepared_request, self.backend._config_for(prepared_request), context,
                )
                # A retry must work even while the original owns the last slot.
                existing = self.backend.store.resolve_submission(identity)
                if existing is not None:
                    if self._authorize(authorize, existing.run_id) != context:
                        raise ControlPlaneForbiddenError("Submission authority changed.")
                    return accepted(existing)
            if resolve_only:
                raise ControlPlaneNotFoundError("No matching submission is recorded.")
            self._ensure_capacity()
            self._claim_workspace(run_id, workspace.workspace)
            try:
                prepare_submission = getattr(
                    self.backend,
                    "prepare_submission",
                    None,
                )
                prepare = getattr(self.backend, "prepare", None)
                if identity is not None and isinstance(self.backend, AgentBusRunBackend):
                    run, created = self.backend.reserve(prepared_request, run_id, identity)
                    if not created:
                        self._release(run_id, workspace.workspace)
                        if self._authorize(authorize, run.run_id) != context:
                            raise ControlPlaneForbiddenError("Submission authority changed.")
                        return accepted(run)
                    created_at = run.created_at
                elif prepare_submission is not None:
                    prepare_submission(prepared_request, run_id)
                elif prepare is not None:
                    prepare(run_id)
                future = self._executor.submit(
                    self._dispatch, run_id, prepared_request, authorize, context,
                )
            except Exception:
                self._release(run_id, workspace.workspace)
                if identity is not None and isinstance(self.backend, AgentBusRunBackend):
                    self.backend._fail_planning_submission(
                        run_id, "Run admission was interrupted before dispatch.",
                        event_type="control_dispatch_interrupted",
                    )
                raise
            active = ActiveRun(
                run_id=run_id,
                workspace=workspace.workspace,
                created_at=created_at,
                future=future,
                operation="create",
            )
            self._active[run_id] = active
            future.add_done_callback(
                lambda _future, item=active: self._completion_callback(item)
            )
        return RunAcceptedResponse(
            run_id=run_id,
            status="pending",
            workspace=workspace.workspace,
            created_at=created_at,
        )

    def resume(self, run_id: str, *, authorize: Authorize = embedded_caller) -> ResumeResponse:
        context = self._authorize(authorize, run_id)
        try:
            workspace = str(Path(self.backend.workspace_for(run_id)).resolve())
        except RunNotFoundError as exc:
            raise ControlPlaneNotFoundError("The requested run was not found.") from exc
        with self._lock:
            self._ensure_open()
            if run_id in self._active:
                raise ControlPlaneConflictError("The run already has an active owner.")
            self._ensure_capacity()
            self._claim_workspace(run_id, workspace)
            try:
                future = self._executor.submit(self._dispatch, run_id, None, authorize, context)
            except Exception:
                self._release(run_id, workspace)
                raise
            active = ActiveRun(
                run_id=run_id,
                workspace=workspace,
                created_at=utc_now(),
                future=future,
                operation="resume",
            )
            self._active[run_id] = active
            future.add_done_callback(
                lambda _future, item=active: self._completion_callback(item)
            )
        return ResumeResponse(run_id=run_id, status="running", resumed=True)

    def cancel(self, run_id: str, reason: str | None = None) -> CancelResponse:
        with self._lock:
            active = self._active.get(run_id)
        try:
            status = self.backend.cancel(run_id, reason)
        except RunNotFoundError as exc:
            raise ControlPlaneNotFoundError("The requested run was not found.") from exc
        if active is None or active.future.done():
            finalize = getattr(self.backend, "finalize_cancellation", None)
            if finalize is not None:
                status = finalize(run_id)
        lifecycle = None
        get_cancellation_state = getattr(
            self.backend,
            "cancellation_state",
            None,
        )
        if get_cancellation_state is not None:
            lifecycle = cancellation_lifecycle(get_cancellation_state(run_id))
        return CancelResponse(
            run_id=run_id,
            status=status.value,
            cancellation_requested=True,
            **({"cancellation": lifecycle} if lifecycle is not None else {}),
        )

    def is_active(self, run_id: str) -> bool:
        with self._lock:
            return run_id in self._active

    def has_active_runs(self) -> bool:
        with self._lock:
            return bool(self._active)

    def shutdown(self, *, wait: bool = True) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._executor.shutdown(wait=wait, cancel_futures=False)
        backend_shutdown = getattr(self.backend, "shutdown", None)
        if backend_shutdown is not None:
            backend_shutdown()

    @staticmethod
    def _workspace_request(request: RunCreateRequest):
        from agentbus.control.models import WorkspaceValidationRequest

        return WorkspaceValidationRequest(
            workspace=request.workspace,
            require_git=bool(
                request.durable
                or request.parallel
                or request.commit_changes
                or request.create_pr
            ),
        )

    def _claim_workspace(self, run_id: str, workspace: str) -> None:
        key = _workspace_key(workspace)
        owner = self._workspace_owners.get(key)
        if owner is not None:
            raise ControlPlaneConflictError(
                f"Workspace already has an active Syndra run: {owner}."
            )
        self._workspace_owners[key] = run_id

    def _completed(self, active: ActiveRun) -> None:
        with self._lock:
            if self._active.get(active.run_id) is not active:
                return
        try:
            # Future exceptions do not otherwise reach the daemon. Log only the
            # type: exception messages can include provider data or credentials.
            if not active.future.cancelled():
                error = active.future.exception()
                if error is not None:
                    self._record_failure(active, active.operation, error)
            finalize = getattr(self.backend, "finalize_cancellation", None)
            if finalize is not None:
                try:
                    finalize(active.run_id)
                except RunNotFoundError:
                    pass
        finally:
            # A failed report/cleanup must not strand a finished worker's owner.
            # Match the operation object so an old callback cannot fence out or
            # release a newer resume of the same run.
            with self._lock:
                if self._active.get(active.run_id) is active:
                    self._release(active.run_id, active.workspace)

    def _completion_callback(self, active: ActiveRun) -> None:
        try:
            self._completed(active)
        except Exception as error:
            # Future callback logging otherwise prints the raw exception, which
            # may contain private paths or tool/provider data. Keep a visible,
            # durable failure category without persisting that payload.
            self._record_failure(active, "completion", error)

    def _record_failure(self, active: ActiveRun, operation: str, error: BaseException) -> None:
        _LOGGER.error("Background %s failed for run %s (%s). Inspect run evidence.",
                      operation, active.run_id, type(error).__name__)
        record = getattr(self.backend, "record_operation_failure", None)
        if record is not None:
            try:
                record(active.run_id, operation, type(error).__name__)
            except (StateStoreError, OSError) as persistence_error:
                _LOGGER.error("Could not persist background failure category (%s).",
                              type(persistence_error).__name__)

    def _release(self, run_id: str, workspace: str) -> None:
        self._active.pop(run_id, None)
        key = _workspace_key(workspace)
        if self._workspace_owners.get(key) == run_id:
            self._workspace_owners.pop(key, None)

    def _ensure_open(self) -> None:
        if self._closed:
            raise ControlPlaneUnavailableError(
                "The control-plane supervisor is shutting down."
            )

    def _ensure_capacity(self) -> None:
        if len(self._active) >= self._max_background_runs:
            raise ControlPlaneUnavailableError(
                "The background run capacity is reached. Retry after a run finishes."
            )


def _workspace_key(workspace: str) -> str:
    return os.path.normcase(str(Path(workspace).resolve()))
