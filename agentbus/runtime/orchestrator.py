import inspect
import threading
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from agentbus.agents.coder import CoderAgent
from agentbus.agents.planner import PlannerAgent, PlannerOutput
from agentbus.agents.reviewer import ReviewerAgent
from agentbus.config import AgentBusConfig
from agentbus.execution.cancellation import CancellationRequested, CancellationToken
from agentbus.execution.cancellation_registry import CancellationRegistry
from agentbus.execution.engine import DurableExecutionEngine
from agentbus.execution.integration import IntegrationCoordinator
from agentbus.execution.leases import LeaseService
from agentbus.execution.models import (
    AttemptStatus,
    ExecutionReport,
    RunStatus,
    TaskExecutionKind,
    TaskStatus,
)
from agentbus.execution.scheduler import ParallelExecutionScheduler
from agentbus.execution.state_store import StateStore, StateStoreError, ToolInvocationNotFoundError
from agentbus.execution.task_graph import (
    PlanContractIssue,
    PlanContractValidationError,
    TaskGraph,
)
from agentbus.execution.worker import LocalTaskWorker
from agentbus.git.branching import generate_branch_name
from agentbus.git.commit_message import generate_commit_message
from agentbus.git.repository import (
    GitRepository,
    GitRepositoryError,
    RepositoryChangeSet,
    WorkspaceRepositoryMismatch,
)
from agentbus.github.pr import GitHubPullRequestClient
from agentbus.github.pr_body import build_pr_body
from agentbus.memory.run_log import RunLogger
from agentbus.models.router import (
    ModelProviderFactory,
    ModelRouter,
    model_request_context,
)
from agentbus.models.errors import ModelCancellationError
from agentbus.repo.context_pack import ContextPackBuilder
from agentbus.repo.scanner import RepoScanner
from agentbus.repo.test_detection import TestCommandDetector
from agentbus.security.redaction import sanitize_json
from agentbus.runtime.durable_workflow import MultiAgentTaskExecutor
from agentbus.runtime.intelligence import (
    PlannerIntelligenceContext,
    PlannerIntelligenceSource,
    PlannerScopeValidator,
    append_planner_intelligence,
)
from agentbus.runtime.intelligence_guidance import (
    build_coder_intelligence,
    build_reviewer_intelligence,
)
from agentbus.runtime.verifier import (
    Verifier,
    VerifierContinuationError,
    review_output,
    review_verification,
    verifier_invocation_id,
)
from agentbus.tools.protocol import ToolInvocationStatus, sha256_json
from agentbus.trace import (
    REPOSITORY_INTELLIGENCE_COMPONENT,
    RuntimeTrace,
    Trace,
    TraceFailure,
    TraceSpanType,
    TraceStatus,
    build_repository_intelligence_trace_evidence,
)
from agentbus.trace.errors import TraceIntegrityError
from agentbus.trace.sealing import (
    repository_state_sha256,
    seal_run_provenance,
)
from agentbus.tools.git_tools import GitTools
from agentbus.tools.runtime import build_managed_tool_runtime
from agentbus.worktrees.manager import GitWorktreeManager
from agentbus.worktrees.errors import WorktreeError
from agentbus.worktrees.models import WorktreePurpose


@dataclass
class OrchestrationResult:
    plan: dict[str, Any]
    coder_summaries: list[str]
    verifier_result: dict[str, Any]
    reviewer_result: dict[str, Any]
    approved: bool
    retry_performed: bool
    final_summary: str
    git_branch: str | None = None
    changed_files: list[str] = field(default_factory=list)
    commit_hash: str | None = None
    pr_url: str | None = None
    pr_error: str | None = None

    @property
    def planner_summary(self) -> str:
        step_count = len(self.plan.get("steps", []))
        return f"{self.plan.get('goal', 'No goal')} ({step_count} steps)"


class MultiAgentOrchestrator:
    def __init__(
        self,
        config: AgentBusConfig | None = None,
        planner: PlannerAgent | None = None,
        coder: CoderAgent | None = None,
        reviewer: ReviewerAgent | None = None,
        verifier: Verifier | None = None,
        logger: RunLogger | None = None,
        scanner: RepoScanner | None = None,
        test_detector: TestCommandDetector | None = None,
        context_builder: ContextPackBuilder | None = None,
        create_branch: bool = False,
        branch_name: str | None = None,
        commit_changes: bool = False,
        open_pr: bool = False,
        pr_base: str = "main",
        git_repository: GitRepository | None = None,
        git_tools: GitTools | None = None,
        pr_client: GitHubPullRequestClient | None = None,
        allow_existing_changes: bool = False,
        state_store: StateStore | None = None,
        durable_crash_hook=None,
        model_router: ModelRouter | None = None,
        parallel_executor_factory=None,
        parallel_final_verifier=None,
        parallel_final_reviewer=None,
        worker_crash_hook=None,
        integration_crash_hook=None,
        lease_clock: Callable[[], datetime] | None = None,
        cancellation: CancellationToken | None = None,
        cancellation_registry: CancellationRegistry | None = None,
        intelligence_source: PlannerIntelligenceSource | None = None,
        planner_scope_validator: PlannerScopeValidator | None = None,
    ):
        self.config = config or AgentBusConfig.from_env()
        self.workspace = self.config.workspace_path
        self.logger = logger or RunLogger(log_dir=self.config.runs_path)
        self.model_router = model_router or ModelRouter(
            self.config,
            logger=self.logger,
        )
        self.model_router.set_logger(self.logger)
        self.planner = planner or PlannerAgent(
            config=self.config,
            model_router=self.model_router,
        )
        self.coder = coder or CoderAgent(
            config=self.config,
            model_router=self.model_router,
        )
        self.reviewer = reviewer or ReviewerAgent(
            config=self.config,
            model_router=self.model_router,
        )
        self.verifier = verifier or Verifier(
            config=self.config,
            cancellation=cancellation,
        )
        self.scanner = scanner or RepoScanner(workspace=str(self.workspace))
        self.test_detector = test_detector or TestCommandDetector(
            workspace=str(self.workspace)
        )
        self.context_builder = context_builder or ContextPackBuilder(
            workspace=str(self.workspace)
        )
        self.git = git_tools or GitTools(workspace=str(self.workspace))
        self.git_repository = git_repository or GitRepository(
            workspace=str(self.workspace)
        )
        self.pr_client = pr_client or GitHubPullRequestClient(
            workspace=str(self.workspace)
        )
        self.create_branch = create_branch
        self.branch_name = branch_name
        self.commit_changes = commit_changes
        self.open_pr = open_pr
        self.pr_base = pr_base
        self.allow_existing_changes = allow_existing_changes
        self._state_store = state_store
        self.durable_crash_hook = durable_crash_hook
        self.parallel_executor_factory = parallel_executor_factory
        self.parallel_final_verifier = parallel_final_verifier
        self.parallel_final_reviewer = parallel_final_reviewer
        self.worker_crash_hook = worker_crash_hook
        self.integration_crash_hook = integration_crash_hook
        self.lease_clock = lease_clock
        self._explicit_cancellation = cancellation
        self._cancellation_registry = cancellation_registry
        self.intelligence_source = intelligence_source
        self.planner_scope_validator = (
            planner_scope_validator or PlannerScopeValidator()
        )
        self._trace_guard = threading.RLock()
        self._intelligence_guard = threading.RLock()
        self._runtime_traces: dict[str, RuntimeTrace] = {}
        self._intelligence_contexts: OrderedDict[
            str,
            PlannerIntelligenceContext,
        ] = OrderedDict()

    def run(self, user_task: str) -> OrchestrationResult:
        cancellation = self._explicit_cancellation
        self._checkpoint_optional(cancellation, "before-orchestration")
        self.logger.log(
            "run_started",
            {
                "workflow": "multi",
                "task_chars": len(user_task),
            },
        )

        git_branch = self._prepare_git_workflow(user_task)
        context_pack, intelligence_context = self._planner_context(user_task)
        self.logger.log("planner_started", {})
        with model_request_context(
            run_id=self.logger.run_id,
            cancellation=cancellation,
        ):
            plan = self.planner.plan(user_task, context_pack=context_pack)
        plan = self._validate_planner_scope(plan, intelligence_context)
        self._checkpoint_optional(cancellation, "after-planner")
        self.logger.log("planner_output", _plan_log_metadata(plan))

        coder_summaries = []
        self.logger.log("coder_started", {"attempt": 1})
        with model_request_context(
            run_id=self.logger.run_id,
            cancellation=cancellation,
        ):
            coder_summaries.append(
                self._call_coder(
                    user_task,
                    plan,
                    cancellation=cancellation,
                    intelligence_context=intelligence_context,
                )
            )

        self._checkpoint_optional(cancellation, "before-verifier")
        verifier_result = self.verifier.verify()
        self._checkpoint_optional(cancellation, "after-verifier")
        self.logger.log("verifier_output", _verifier_log_metadata(verifier_result))

        reviewer_result = self._review(
            user_task,
            plan,
            verifier_result,
            intelligence_context=intelligence_context,
        )
        retry_performed = False

        if not reviewer_result["approved"]:
            retry_performed = True
            self.logger.log(
                "retry_started",
                {
                    "reason": "reviewer_rejected",
                    "required_fix_count": len(
                        reviewer_result.get("required_fixes", [])
                    ),
                },
            )
            self.logger.log("coder_started", {"attempt": 2})
            with model_request_context(
                run_id=self.logger.run_id,
                cancellation=cancellation,
            ):
                coder_summaries.append(
                    self._call_coder(
                        user_task,
                        plan,
                        reviewer_feedback=reviewer_result,
                        cancellation=cancellation,
                        intelligence_context=intelligence_context,
                    )
                )
            self._checkpoint_optional(cancellation, "before-retry-verifier")
            verifier_result = self.verifier.verify()
            self._checkpoint_optional(cancellation, "after-retry-verifier")
            self.logger.log(
                "verifier_output",
                _verifier_log_metadata(verifier_result),
            )
            reviewer_result = self._review(
                user_task,
                plan,
                verifier_result,
                intelligence_context=intelligence_context,
            )

        approved = bool(reviewer_result["approved"])
        changed_files, commit_hash, pr_url, pr_error = self._finalize_git_workflow(
            user_task=user_task,
            plan=plan,
            verifier_result=verifier_result,
            reviewer_result=reviewer_result,
            approved=approved,
            git_branch=git_branch,
        )
        final_summary = self._final_summary(approved, reviewer_result, verifier_result)
        result = OrchestrationResult(
            plan=plan,
            coder_summaries=coder_summaries,
            verifier_result=verifier_result,
            reviewer_result=reviewer_result,
            approved=approved,
            retry_performed=retry_performed,
            final_summary=final_summary,
            git_branch=git_branch,
            changed_files=changed_files,
            commit_hash=commit_hash,
            pr_url=pr_url,
            pr_error=pr_error,
        )

        self.logger.log(
            "orchestration_finished",
            {
                "approved": approved,
                "retry_performed": retry_performed,
                "summary_chars": len(final_summary),
            },
        )
        self.logger.log("run_finished", {"summary_chars": len(final_summary)})
        return result

    @property
    def state_store(self) -> StateStore:
        if self._state_store is None:
            self._state_store = StateStore(self.config.state_database_path)
        return self._state_store

    def _cancellation_registry_for_use(self) -> CancellationRegistry:
        if self._cancellation_registry is None:
            self._cancellation_registry = CancellationRegistry(self.state_store)
        return self._cancellation_registry

    def _cancellation_for(
        self,
        run_id: str,
        *,
        prepare: bool = False,
    ) -> CancellationToken:
        registry = self._cancellation_registry_for_use()
        if self._explicit_cancellation is not None:
            return registry.register(run_id, self._explicit_cancellation)
        if prepare:
            return registry.prepare(run_id)
        return registry.get(run_id)

    def _bind_component_cancellation(
        self,
        cancellation: CancellationToken,
    ) -> None:
        if hasattr(self.verifier, "cancellation"):
            self.verifier.cancellation = cancellation

    def create_durable_run(
        self,
        user_task: str,
        *,
        run_id: str | None = None,
    ) -> str:
        """Plan and persist an opt-in durable run without executing a task."""
        run_id = run_id or uuid.uuid4().hex
        cancellation = self._cancellation_for(run_id, prepare=True)
        self._bind_component_cancellation(cancellation)
        self.logger = RunLogger(log_dir=self.config.runs_path, run_id=run_id)
        self.model_router.set_logger(self.logger)
        self.logger.log(
            "run_started",
            {
                "workflow": "multi",
                "durable": True,
                "task_chars": len(user_task),
            },
        )
        cancellation.checkpoint("orchestrator", stage="before-workspace-validation")
        git_top_level = self._validate_workspace_repository()
        parallel_enabled = bool(self.config.parallel_execution)
        base_commit = (
            self.git_repository.head_commit(short=False) if parallel_enabled else None
        )
        snapshot = getattr(self.git_repository, "worktree_snapshot", None)
        workspace_baseline = snapshot() if snapshot is not None else {}
        capture_review_baseline = getattr(
            self.git_repository,
            "capture_review_baseline",
            None,
        )
        workspace_review_baseline = (
            capture_review_baseline()
            if capture_review_baseline is not None
            else None
        )
        git_branch = None if parallel_enabled else self._prepare_git_workflow(user_task)
        initial_head = None
        if self._git_workflow_requested() and self.git_repository.is_git_repo():
            initial_head = base_commit or self.git_repository.head_commit(short=False)

        context_pack, intelligence_context = self._planner_context(user_task)
        cancellation.checkpoint("orchestrator", stage="before-planner")
        self.logger.log("planner_started", {})
        with model_request_context(run_id=run_id, cancellation=cancellation):
            plan = self._plan_durable(
                user_task,
                context_pack,
                intelligence_context,
                cancellation,
            )
        cancellation.checkpoint("orchestrator", stage="after-planner")
        self.logger.log("planner_output", _plan_log_metadata(plan))
        metadata = {
            "git": {
                "requested": self._git_workflow_requested(),
                "create_branch": self.create_branch,
                "commit_changes": self.commit_changes,
                "open_pr": self.open_pr,
                "pr_base": self.pr_base,
                "branch": git_branch,
                "branch_name": self.branch_name,
                "initial_head": initial_head,
            },
            "model_routing": self.config.safe_model_summary(),
            "tool_runtime": {
                "resource_budget": self.config.tool_resource_budget.model_dump(
                    mode="json"
                ),
            },
            "planner_model_result": _last_model_result(self.planner),
            "workspace_repository": {
                "workspace": str(self.workspace),
                "git_top_level": str(git_top_level),
            },
            "final_review": {"required": True, "status": "pending"},
            "workspace_baseline": workspace_baseline,
            "workspace_review_baseline": workspace_review_baseline,
            "repository_revisions": {"base_commit": initial_head},
            "parallel_execution": {
                "enabled": parallel_enabled,
                "max_workers": self.config.max_workers,
                "lease_seconds": self.config.worker_lease_seconds,
                "heartbeat_seconds": self.config.worker_heartbeat_seconds,
                "worktree_root": str(self.config.worktree_root_path),
                "keep_worktrees": self.config.keep_worktrees,
                "integration_strategy": self.config.integration_strategy,
                "base_commit": base_commit,
                "workers_used": [],
                "integration_order": [],
            },
        }
        if intelligence_context is not None:
            metadata["repository_intelligence"] = (
                intelligence_context.safe_metadata()
            )
        engine = self._durable_engine(
            run_id,
            executor=False,
            attach_trace=False,
        )
        engine.create_run(
            user_task,
            plan,
            workflow_type="multi",
            model=self.config.resolve_model("coder"),
            workspace=str(self.workspace),
            context_summary=context_pack,
            metadata=metadata,
            run_id=run_id,
        )
        runtime_trace = self._trace_for_run(
            run_id,
            reconcile=False,
            root_attributes={
                "durable": True,
                "parallel": parallel_enabled,
                "workspace_repository_validated": True,
            },
        )
        with runtime_trace.scope(runtime_trace.root_context):
            planning_span = runtime_trace.start_span(
                TraceSpanType.PLANNING,
                "planner",
                attributes={
                    "step_count": len(plan.get("steps", [])),
                    "provider": self.config.provider_name,
                },
            )
            plan_output = runtime_trace.capture_json_output(
                planning_span,
                "planner.output",
                plan,
            )
            runtime_trace.finish_span(
                planning_span,
                output_references=[plan_output] if plan_output is not None else [],
            )
            self._record_repository_intelligence_trace(
                runtime_trace,
                user_task,
                intelligence_context,
            )
            runtime_trace.replay_checkpoint(
                "plan_created",
                "plan-created",
                durable_state={
                    "planner_output": plan,
                    "workspace_validated": True,
                },
            )
            persisted_run = self.state_store.get_run(run_id)
            runtime_trace.replay_checkpoint(
                "graph_persisted",
                "task-graph-persisted",
                durable_state={
                    "graph": persisted_run.graph_data,
                    "planner_output": persisted_run.planner_output,
                    "workspace_validated": True,
                },
            )
        self.state_store.update_run_details(
            run_id,
            metadata_updates={
                "execution_trace": {
                    "trace_id": runtime_trace.trace_id,
                    "storage": "local_content_addressed",
                    "status": "recording",
                }
            },
            event_type="execution_trace_started",
        )
        return run_id

    def run_durable(self, run_id: str, *, resume: bool = False) -> ExecutionReport:
        """Execute or resume a persisted multi-agent run and finalize Git safely."""
        self.logger = RunLogger(log_dir=self.config.runs_path, run_id=run_id)
        self.model_router.set_logger(self.logger)
        if resume and self._explicit_cancellation is None:
            cancellation = self._cancellation_registry_for_use().recover(run_id)
        else:
            cancellation = self._cancellation_for(run_id)
        self._bind_component_cancellation(cancellation)
        persisted = self.state_store.get_run(run_id)
        runtime_trace = self._trace_for_run(run_id, reconcile=resume)
        if resume:
            with build_managed_tool_runtime(
                workspace=self.workspace,
                state_store=self.state_store,
                cancellation_registry=self._cancellation_registry_for_use(),
                runtime_trace=runtime_trace,
            ) as recovery_runtime:
                recovery_runtime.recover_run(run_id)
        with runtime_trace.scope(runtime_trace.root_context):
            if cancellation.is_requested:
                report = self._durable_engine(
                    run_id,
                    executor=False,
                ).finalize_cancellation(run_id)
            else:
                try:
                    parallel = persisted.metadata.get("parallel_execution", {})
                    if isinstance(parallel, dict) and parallel.get("enabled"):
                        scheduler = self._parallel_scheduler(run_id)
                        report = scheduler.run(run_id, resume=resume)
                        if report.status == RunStatus.WAITING_FOR_REVIEW:
                            cancellation.checkpoint(
                                "orchestrator",
                                stage="before-final-integration-review",
                            )
                            report = self._run_parallel_final_review(run_id)
                        if report.status == RunStatus.SUCCEEDED:
                            cancellation.checkpoint(
                                "orchestrator",
                                stage="before-parallel-git-finalization",
                            )
                            report = self._finalize_parallel_git(run_id)
                    else:
                        with self._durable_engine(run_id) as engine:
                            report = (
                                engine.resume(run_id)
                                if resume
                                else engine.run_until_blocked(run_id)
                            )
                        if report.status == RunStatus.WAITING_FOR_REVIEW:
                            cancellation.checkpoint(
                                "orchestrator",
                                stage="before-final-review",
                            )
                            report = self._run_final_review(run_id)
                        if report.status == RunStatus.SUCCEEDED:
                            cancellation.checkpoint(
                                "orchestrator",
                                stage="before-git-finalization",
                            )
                            report = self._finalize_durable_git(run_id)
                except (CancellationRequested, ModelCancellationError):
                    report = self._durable_engine(
                        run_id,
                        executor=False,
                    ).finalize_cancellation(run_id)
        self._finish_trace_for_report(runtime_trace, report)
        return report

    def resume_durable(self, run_id: str) -> ExecutionReport:
        return self.run_durable(run_id, resume=True)

    def get_durable_report(self, run_id: str) -> ExecutionReport:
        return self._durable_engine(run_id, executor=False).get_report(run_id)

    def _durable_engine(
        self,
        run_id: str,
        *,
        executor: bool = True,
        attach_trace: bool = True,
    ) -> DurableExecutionEngine:
        logger = RunLogger(log_dir=self.config.runs_path, run_id=run_id)
        task_executor = None
        if executor:
            cancellation = self._cancellation_for(run_id)
            persisted = self.state_store.get_run(run_id)
            task_executor = MultiAgentTaskExecutor(
                coder=self.coder,
                verifier=self.verifier,
                reviewer=self.reviewer,
                git_tools=self.git,
                git_repository=self.git_repository,
                workspace=str(self.workspace),
                cancellation=cancellation,
                runtime_trace=self._trace_for_run(run_id),
                tool_runtime=build_managed_tool_runtime(
                    workspace=self.workspace,
                    state_store=self.state_store,
                    cancellation_registry=self._cancellation_registry_for_use(),
                    mcp_server_configs=self.config.mcp_server_configs,
                    mcp_run_id=run_id,
                    runtime_trace=self._trace_for_run(run_id),
                ),
                intelligence_context=self._intelligence_context_for_plan(
                    persisted.original_task,
                    persisted.planner_output,
                ),
            )
        return DurableExecutionEngine(
            self.state_store,
            task_executor,
            logger=logger,
            crash_hook=self.durable_crash_hook,
            cancellation=self._cancellation_for(run_id),
            cancellation_registry=self._cancellation_registry_for_use(),
            runtime_trace=(
                self._trace_for_run(run_id) if attach_trace else None
            ),
        )

    def _parallel_scheduler(self, run_id: str) -> ParallelExecutionScheduler:
        cancellation = self._cancellation_for(run_id)
        run = self.state_store.get_run(run_id)
        parallel = run.metadata.get("parallel_execution", {})
        if not isinstance(parallel, dict):
            raise GitRepositoryError("Persisted parallel execution metadata is invalid.")
        manager = GitWorktreeManager(
            self.workspace,
            parallel.get("worktree_root") or self.config.worktree_root_path,
            self.state_store,
        )
        lease_options = {"clock": self.lease_clock} if self.lease_clock else {}
        leases = LeaseService(
            self.state_store,
            lease_seconds=float(
                parallel.get("lease_seconds", self.config.worker_lease_seconds)
            ),
            **lease_options,
        )
        integration = IntegrationCoordinator(
            self.state_store,
            manager,
            crash_hook=self.integration_crash_hook,
        )

        def worker_factory(worker_id: str) -> LocalTaskWorker:
            return LocalTaskWorker(
                worker_id=worker_id,
                store=self.state_store,
                lease_service=leases,
                worktree_manager=manager,
                executor_factory=lambda workspace: self._parallel_task_executor(
                    workspace,
                    cancellation,
                    run_id,
                    worker_id,
                ),
                heartbeat_seconds=float(
                    parallel.get(
                        "heartbeat_seconds", self.config.worker_heartbeat_seconds
                    )
                ),
                cancellation=cancellation,
                crash_hook=self.worker_crash_hook,
                runtime_trace=self._trace_for_run(run_id),
            )

        return ParallelExecutionScheduler(
            store=self.state_store,
            worktree_manager=manager,
            lease_service=leases,
            integration=integration,
            worker_factory=worker_factory,
            max_workers=int(parallel.get("max_workers", 1)),
            cancellation=cancellation,
            cancellation_registry=self._cancellation_registry_for_use(),
        )

    def _parallel_task_executor(
        self,
        workspace: Path,
        cancellation: CancellationToken | None = None,
        run_id: str | None = None,
        worker_id: str | None = None,
    ):
        if self.parallel_executor_factory is not None:
            return self.parallel_executor_factory(workspace)
        config = self.config.with_overrides(
            workspace_dir=str(workspace), parallel_execution=False
        )
        logger = RunLogger(log_dir=self.config.runs_path, run_id=run_id)
        factory = ModelProviderFactory(
            config,
            builders=dict(self.model_router.provider_factory.builders),
        )
        router = ModelRouter(
            config,
            provider_factory=factory,
            logger=logger,
            usage_ledger=self.model_router.usage_ledger,
            sleeper=self.model_router.sleeper,
            jitter=self.model_router.jitter,
            runtime_trace=(
                self._trace_for_run(run_id)
                if run_id is not None
                else None
            ),
        )
        repository = GitRepository(str(workspace))
        intelligence_context = None
        if run_id is not None:
            persisted = self.state_store.get_run(run_id)
            intelligence_context = self._intelligence_context_for_plan(
                persisted.original_task,
                persisted.planner_output,
            )
        return MultiAgentTaskExecutor(
            coder=CoderAgent(config=config, model_router=router),
            verifier=Verifier(config=config, cancellation=cancellation),
            reviewer=ReviewerAgent(config=config, model_router=router),
            git_tools=GitTools(str(workspace)),
            git_repository=repository,
            workspace=str(workspace),
            cancellation=cancellation,
            runtime_trace=(
                self._trace_for_run(run_id)
                if run_id is not None
                else None
            ),
            worker_id=worker_id,
            tool_runtime=build_managed_tool_runtime(
                workspace=self.workspace,
                worktree=workspace,
                state_store=self.state_store,
                cancellation_registry=self._cancellation_registry_for_use(),
                owned_worktree=True,
                mcp_server_configs=self.config.mcp_server_configs,
                mcp_run_id=run_id,
                runtime_trace=(
                    self._trace_for_run(run_id)
                    if run_id is not None
                    else None
                ),
            ),
            intelligence_context=intelligence_context,
        )

    def _trace_for_run(
        self,
        run_id: str,
        *,
        reconcile: bool = True,
        root_attributes: dict[str, Any] | None = None,
    ) -> RuntimeTrace:
        with self._trace_guard:
            existing = self._runtime_traces.get(run_id)
            if existing is not None:
                return existing
            runtime = RuntimeTrace.open(
                self.state_store,
                run_id,
                object_root=self.config.trace_store_path,
                workspace=self.workspace,
                root_attributes=root_attributes,
                reconcile=reconcile,
            )
            set_runtime_trace = getattr(
                self.model_router,
                "set_runtime_trace",
                None,
            )
            if set_runtime_trace is not None:
                set_runtime_trace(runtime)
            self._runtime_traces[run_id] = runtime
            return runtime

    def _finish_trace_for_report(
        self,
        runtime_trace: RuntimeTrace,
        report: ExecutionReport,
    ) -> None:
        statuses = {
            RunStatus.SUCCEEDED: TraceStatus.SUCCEEDED,
            RunStatus.FAILED: TraceStatus.FAILED,
            RunStatus.CANCELLED: TraceStatus.CANCELLED,
        }
        status = statuses.get(report.status)
        if status is None:
            return
        if runtime_trace.active:
            with runtime_trace.scope(runtime_trace.root_context):
                report_span = runtime_trace.start_span(
                    TraceSpanType.CUSTOM,
                    "durable run report",
                    attributes={
                        "run_status": report.status.value,
                        "successful_task_count": len(report.successful_tasks),
                        "failed_task_count": len(report.failed_tasks),
                        "changed_file_count": len(report.changed_files),
                    },
                )
                report_output = runtime_trace.capture_json_output(
                    report_span,
                    "run.report",
                    report.model_dump(mode="json"),
                )
                runtime_trace.finish_span(
                    report_span,
                    output_references=(
                        [report_output] if report_output is not None else []
                    ),
                )
            failure = None
            if status == TraceStatus.FAILED:
                failure = TraceFailure(
                    category="durable_run_failed",
                    message=report.failure_reason or "Durable run failed.",
                    retryable=False,
                )
            trace = runtime_trace.finish(
                status=status,
                failure=failure,
                attributes={
                    "final_status": report.status.value,
                    "side_effects_persisted": report.side_effects_persisted,
                },
            )
        else:
            trace = runtime_trace.snapshot()
        if trace is None or trace.completed_at is None:
            return
        self._seal_run_provenance(runtime_trace, report, trace)

    def _seal_run_provenance(
        self,
        runtime_trace: RuntimeTrace,
        report: ExecutionReport,
        trace: Trace,
    ) -> None:
        try:
            manifest = self.state_store.find_run_provenance_manifest(
                report.run_id
            )
            if manifest is None:
                run = self.state_store.get_run(report.run_id)
                manifest = seal_run_provenance(
                    trace,
                    state_store=self.state_store,
                    object_store=runtime_trace.object_store,
                    configuration={
                        "workflow_type": run.workflow_type,
                        "model": run.model,
                        "model_routes": self.config.safe_model_summary(),
                        "parallel_execution": run.metadata.get(
                            "parallel_execution",
                            {},
                        ),
                    },
                    task_graph=run.graph_data,
                    final_repository_tree_sha256=repository_state_sha256(
                        self.git_repository,
                        changed_files=report.changed_files,
                        commit_identifier=run.commit_identifier,
                    ),
                )
            self.state_store.update_run_details(
                report.run_id,
                metadata_updates={
                    "execution_trace": {
                        "trace_id": trace.trace_id,
                        "storage": "local_content_addressed",
                        "status": "sealed",
                        "provenance_root": manifest.integrity_root,
                        "replayability": manifest.replayability.value,
                    }
                },
                event_type="execution_trace_sealed",
            )
            self.logger.log(
                "execution_trace_sealed",
                {
                    "run_id": report.run_id,
                    "trace_id": trace.trace_id,
                    "provenance_root": manifest.integrity_root,
                    "replayability": manifest.replayability.value,
                },
            )
        except Exception as exc:
            failure_status = (
                "integrity_error"
                if isinstance(exc, TraceIntegrityError)
                else "degraded"
            )
            try:
                self.state_store.update_run_details(
                    report.run_id,
                    metadata_updates={
                        "execution_trace": {
                            "trace_id": trace.trace_id,
                            "storage": "local_content_addressed",
                            "status": failure_status,
                            "failure_category": type(exc).__name__,
                        }
                    },
                    event_type="execution_trace_sealing_failed",
                )
                self.logger.log(
                    "execution_trace_sealing_failed",
                    {
                        "run_id": report.run_id,
                        "trace_id": trace.trace_id,
                        "failure_category": type(exc).__name__,
                        "critical_integrity_error": isinstance(
                            exc,
                            TraceIntegrityError,
                        ),
                    },
                )
            except Exception:
                pass

    def _run_final_review(self, run_id: str) -> ExecutionReport:
        cancellation = self._cancellation_for(run_id)
        cancellation.checkpoint(
            "final-review",
            stage="before-final-verification",
        )
        run = self.state_store.get_run(run_id)
        if run.status != RunStatus.WAITING_FOR_REVIEW:
            return self.get_durable_report(run_id)

        persisted_review = run.metadata.get("final_review", {})
        if isinstance(persisted_review, dict):
            persisted_status = persisted_review.get("status")
            if persisted_status in {
                "approved",
                "rejected",
                "blocked_by_verification",
            }:
                approved = persisted_status == "approved"
                self.state_store.update_run_status(
                    run_id,
                    RunStatus.SUCCEEDED if approved else RunStatus.FAILED,
                    failure_reason=(
                        None
                        if approved
                        else (
                            "Final verification failed."
                            if persisted_status == "blocked_by_verification"
                            else "Final reviewer rejected the run."
                        )
                    ),
                    event_type="final_review_state_reconciled",
                )
                return self.get_durable_report(run_id)

        review_baseline = run.metadata.get("workspace_review_baseline")
        before_verification = self._cumulative_review_candidate(
            self.git_repository, review_baseline,
        )
        if self._requires_final_verification(run_id):
            verifier_result = self._trace_runtime_call(
                run_id,
                TraceSpanType.VERIFIER,
                "final verifier",
                lambda: self._verify_final(run_id),
                capture="json",
            )
        else:
            verifier_result = self._analysis_final_verifier_result()
            self.state_store.record_event(
                run_id,
                "final_verification_not_applicable",
                {"reason": "analysis_only"},
            )
            self.logger.log(
                "final_verification_not_applicable",
                {"run_id": run_id, "reason": "analysis_only"},
            )
        cancellation.checkpoint(
            "final-review",
            stage="after-final-verification",
        )
        baseline = run.metadata.get("workspace_baseline", {})
        changed_since_review_baseline = getattr(
            self.git_repository,
            "changed_files_since_review_baseline",
            None,
        )
        changed_since = getattr(self.git_repository, "changed_since", None)
        changed_files = (
            changed_since_review_baseline(review_baseline)
            if (
                changed_since_review_baseline is not None
                and isinstance(review_baseline, dict)
            )
            else (
                changed_since(baseline)
                if changed_since is not None and isinstance(baseline, dict)
                else run.changed_files or self.git_repository.changed_files()
            )
        )
        changes = self._repository_changes(changed_files)
        candidate = self._cumulative_review_candidate(
            self.git_repository,
            review_baseline,
        )
        if before_verification != candidate:
            return self._fail_final_source_identity(
                run_id, changed_files, changes, stage="during_final_verification",
            )
        source_evidence = self._final_review_evidence(
            run_id, review_baseline, candidate, changes,
        )
        source_evidence["verification"] = review_verification(
            verifier_result, candidate.get("identity_sha256") if candidate else None,
        )
        self._checkpoint_final_verifier(
            run_id,
            verifier_result,
            source_evidence=source_evidence,
        )
        verifier_status = str(
            verifier_result.get("status")
            or ("passed" if verifier_result.get("passed") else "failed")
        )
        if verifier_result.get("passed") is not True:
            self.state_store.update_run_details(
                run_id,
                verifier_status=verifier_status,
                reviewer_status="not_run",
                changed_files=changed_files,
                metadata_updates={
                    "artifact_hygiene": changes.to_metadata(),
                    "verifier_artifact_suppression_active": bool(
                        verifier_result.get("artifact_suppression_active")
                    ),
                    "final_review": {
                        "required": True,
                        "status": "blocked_by_verification",
                        "review_evidence": source_evidence,
                        "summary": "Final verification failed before review.",
                        "issues": [],
                        "required_fixes": [
                            verifier_result.get("reason")
                            or "Make the final verification command pass."
                        ],
                        "unplanned_affected_components": [],
                        "missing_tests": [],
                        "boundary_violations": [],
                        "index_uncertainty": [],
                    }
                },
                event_type="final_verification_failed",
            )
            self.state_store.update_run_status(
                run_id,
                RunStatus.FAILED,
                failure_reason="Final verification failed.",
                event_type="durable_run_final_verification_failed",
            )
            return self.get_durable_report(run_id)

        cumulative_diff = getattr(
            self.git_repository,
            "review_diff_since_baseline",
            None,
        )
        if (
            cumulative_diff is not None
            and isinstance(review_baseline, dict)
            and isinstance(candidate, dict)
        ):
            git_diff = cumulative_diff(
                review_baseline,
                max_chars=30_000,
                paths=changes.review_files,
                candidate=candidate,
            )
        else:
            review_diff = getattr(self.git_repository, "review_diff", None)
            git_diff = (
                review_diff(max_chars=30_000, paths=changes.changed_files)
                if review_diff is not None
                else self._fallback_review_diff(changes)
            )
        if not self._cumulative_candidate_is_current(
            self.git_repository,
            review_baseline,
            candidate,
        ):
            return self._fail_final_source_identity(
                run_id,
                changed_files,
                changes,
                stage="before_final_reviewer",
            )
        cancellation.checkpoint(
            "final-review",
            stage="before-final-reviewer",
        )
        reviewer_result = self._trace_runtime_call(
            run_id,
            TraceSpanType.REVIEWER,
            "final reviewer",
            lambda: self._review_with_context(
                run_id=run_id,
                cancellation=cancellation,
                user_task=run.original_task,
                plan=run.planner_output,
                git_diff=git_diff,
                test_output=review_output(source_evidence["verification"]),
                changes=changes,
                analysis_artifacts=self._analysis_artifacts_for_review(run_id),
                review_evidence=source_evidence,
            ),
            capture="json",
            attributes={"review_scope": "whole_run"},
        )
        cancellation.checkpoint(
            "final-review",
            stage="after-final-reviewer",
        )
        if not self._cumulative_candidate_is_current(
            self.git_repository,
            review_baseline,
            candidate,
        ):
            return self._fail_final_source_identity(
                run_id,
                changed_files,
                changes,
                stage="after_final_reviewer",
            )
        approved = bool(reviewer_result.get("approved"))
        self.state_store.update_run_details(
            run_id,
            verifier_status=verifier_status,
            reviewer_status="approved" if approved else "rejected",
            changed_files=changed_files,
            metadata_updates={
                "artifact_hygiene": changes.to_metadata(),
                "verifier_artifact_suppression_active": bool(
                    verifier_result.get("artifact_suppression_active")
                ),
                "final_review": {
                    "required": True,
                    "status": "approved" if approved else "rejected",
                    "summary": reviewer_result.get("summary", ""),
                    "issues": reviewer_result.get("issues", []),
                    "required_fixes": reviewer_result.get("required_fixes", []),
                    "unplanned_affected_components": reviewer_result.get(
                        "unplanned_affected_components",
                        [],
                    ),
                    "missing_tests": reviewer_result.get("missing_tests", []),
                    "boundary_violations": reviewer_result.get(
                        "boundary_violations",
                        [],
                    ),
                    "index_uncertainty": reviewer_result.get(
                        "index_uncertainty",
                        [],
                    ),
                    "review_evidence": source_evidence,
                },
                "final_reviewer_model_result": _last_model_result(self.reviewer),
            },
            event_type="final_review_completed",
        )
        self.state_store.update_run_status(
            run_id,
            RunStatus.SUCCEEDED if approved else RunStatus.FAILED,
            failure_reason=None if approved else "Final reviewer rejected the run.",
            event_type=(
                "durable_run_succeeded"
                if approved
                else "durable_run_final_review_rejected"
            ),
        )
        return self.get_durable_report(run_id)

    def _run_parallel_final_review(self, run_id: str) -> ExecutionReport:
        cancellation = self._cancellation_for(run_id)
        cancellation.checkpoint(
            "final-review",
            stage="before-integration-finalization",
        )
        run = self.state_store.get_run(run_id)
        if run.status != RunStatus.WAITING_FOR_REVIEW:
            return self.get_durable_report(run_id)
        persisted_review = run.metadata.get("final_review", {})
        if isinstance(persisted_review, dict) and persisted_review.get("status") in {
            "approved",
            "rejected",
            "blocked_by_verification",
        }:
            approved = persisted_review.get("status") == "approved"
            self.state_store.update_run_status(
                run_id,
                RunStatus.SUCCEEDED if approved else RunStatus.FAILED,
                failure_reason=None if approved else "Parallel final acceptance failed.",
                event_type="final_review_state_reconciled",
            )
            return self.get_durable_report(run_id)
        parallel = run.metadata.get("parallel_execution", {})
        if not isinstance(parallel, dict):
            raise GitRepositoryError("Persisted parallel execution metadata is invalid.")
        worktree_id = parallel.get("integration_worktree_id")
        base_commit = parallel.get("base_commit")
        if not isinstance(worktree_id, str) or not worktree_id:
            raise GitRepositoryError(
                "Parallel run is missing its persisted integration worktree ID."
            )
        if not isinstance(base_commit, str) or not base_commit:
            raise GitRepositoryError("Parallel run is missing its exact base commit.")
        try:
            manager = GitWorktreeManager(
                self.workspace,
                parallel.get("worktree_root") or self.config.worktree_root_path,
                self.state_store,
            )
            integration_worktree = self.state_store.get_worktree(worktree_id)
            if (
                integration_worktree.run_id != run_id
                or integration_worktree.purpose != WorktreePurpose.INTEGRATION
            ):
                raise GitRepositoryError(
                    "Persisted integration worktree ownership does not match the run."
                )
            integration_path = manager.validate(integration_worktree)
        except (StateStoreError, WorktreeError) as exc:
            raise GitRepositoryError(
                f"Unable to validate the persisted integration worktree: {exc}"
            ) from exc
        repository = GitRepository(str(integration_path))
        repository.validate_workspace()
        self._checkpoint_integration(
            run_id,
            base_commit=base_commit,
            integration_commit=repository.head_commit(short=False),
        )
        verifier, reviewer = self._parallel_final_runtime(
            integration_path,
            cancellation,
            run_id,
        )
        self.state_store.record_event(
            run_id,
            "final_integration_verification_started",
            {"integration_worktree": str(integration_path)},
        )
        verify = verifier.verify
        # A recovered terminal invocation must match the original integration tree.
        verified_state = repository.repository_state_sha256()
        previous_state = run.metadata.get("integration_verification_source")
        if previous_state is None:
            self.state_store.update_run_details(
                run_id,
                metadata_updates={"integration_verification_source": verified_state},
                event_type="integration_verification_source_bound",
            )
        elif previous_state != verified_state:
            files = repository.changed_files_between(base_commit)
            return self._fail_final_source_identity(
                run_id, files, repository.change_set(files), stage="before_integration_reuse",
            )
        with build_managed_tool_runtime(
            workspace=self.workspace,
            worktree=integration_path,
            state_store=self.state_store,
            cancellation_registry=self._cancellation_registry_for_use(),
            owned_worktree=True,
            mcp_server_configs=self.config.mcp_server_configs,
            mcp_run_id=run_id,
            runtime_trace=self._trace_for_run(run_id),
        ) as tool_runtime:
            tool_runtime.recover_run(run_id)
            verifier_result = self._trace_runtime_call(
                run_id,
                TraceSpanType.VERIFIER,
                "final integration verifier",
                lambda: self._call_with_supported_arguments(
                    verify,
                    {
                        "require_command": True,
                        "tool_runtime": tool_runtime,
                        "run_id": run_id,
                        "task_id": self._final_tool_task_id(run_id),
                        "invocation_key": "final-integration",
                        "workspace_trusted": True,
                        "provider_consented": True,
                    },
                ),
                capture="json",
            )
        cancellation.checkpoint(
            "final-review",
            stage="after-integration-verification",
        )
        changed_files = repository.changed_files_between(base_commit)
        changes = repository.change_set(changed_files)
        integration_commit = repository.head_commit(short=False)
        integration_state_sha256 = repository.repository_state_sha256()
        if integration_state_sha256 != verified_state:
            return self._fail_final_source_identity(
                run_id, changed_files, changes, stage="during_integration_verification",
            )
        source_evidence = {
            "verification": review_verification(verifier_result, integration_state_sha256),
            "schema_version": 1,
            "diff_scope": "cumulative_run",
            "execution_mode": "parallel_integration",
            "base_commit": base_commit,
            "candidate_commit": integration_commit,
            "candidate_state_sha256": integration_state_sha256,
            "changed_files": changes.changed_files,
            "review_files": changes.review_files,
            "commit_eligible_files": changes.commit_files,
        }
        self._checkpoint_final_verifier(
            run_id,
            verifier_result,
            integrated=True,
            source_evidence=source_evidence,
        )
        parallel = {**parallel, "integration_commit": integration_commit}
        if verifier_result.get("passed") is not True:
            self.state_store.update_run_details(
                run_id,
                verifier_status=verifier_result.get("status") or "failed",
                reviewer_status="not_run",
                changed_files=changed_files,
                metadata_updates={
                    "parallel_execution": parallel,
                    "artifact_hygiene": changes.to_metadata(),
                    "verifier_artifact_suppression_active": bool(
                        verifier_result.get("artifact_suppression_active")
                    ),
                    "final_review": {
                        "required": True,
                        "status": "blocked_by_verification",
                        "review_evidence": source_evidence,
                        "summary": "Integrated final verification failed.",
                        "issues": [],
                        "required_fixes": [
                            verifier_result.get("reason")
                            or "Make integrated verification pass."
                        ],
                        "unplanned_affected_components": [],
                        "missing_tests": [],
                        "boundary_violations": [],
                        "index_uncertainty": [],
                    },
                },
                event_type="final_integration_verification_failed",
            )
            self.state_store.update_run_status(
                run_id,
                RunStatus.FAILED,
                failure_reason="Integrated final verification failed.",
                event_type="durable_run_final_verification_failed",
            )
            return self.get_durable_report(run_id)
        git_diff = repository.commit_diff(base_commit, max_chars=30_000)
        cancellation.checkpoint(
            "final-review",
            stage="before-integration-reviewer",
        )
        if (
            repository.head_commit(short=False) != integration_commit
            or repository.repository_state_sha256() != integration_state_sha256
        ):
            return self._fail_final_source_identity(
                run_id,
                changed_files,
                changes,
                stage="before_parallel_final_reviewer",
            )
        reviewer_result = self._trace_runtime_call(
            run_id,
            TraceSpanType.REVIEWER,
            "final integration reviewer",
            lambda: self._review_with_context(
                run_id=run_id,
                cancellation=cancellation,
                user_task=run.original_task,
                plan=run.planner_output,
                git_diff=git_diff,
                test_output=review_output(source_evidence["verification"]),
                changes=changes,
                reviewer=reviewer,
                review_evidence=source_evidence,
            ),
            capture="json",
            attributes={"review_scope": "integrated_run"},
        )
        cancellation.checkpoint(
            "final-review",
            stage="after-integration-reviewer",
        )
        if (
            repository.head_commit(short=False) != integration_commit
            or repository.repository_state_sha256() != integration_state_sha256
        ):
            return self._fail_final_source_identity(
                run_id,
                changed_files,
                changes,
                stage="after_parallel_final_reviewer",
            )
        approved = bool(reviewer_result.get("approved"))
        self.state_store.update_run_details(
            run_id,
            verifier_status="passed",
            reviewer_status="approved" if approved else "rejected",
            changed_files=changed_files,
            metadata_updates={
                "parallel_execution": parallel,
                "artifact_hygiene": changes.to_metadata(),
                "verifier_artifact_suppression_active": bool(
                    verifier_result.get("artifact_suppression_active")
                ),
                "final_review": {
                    "required": True,
                    "status": "approved" if approved else "rejected",
                    "summary": reviewer_result.get("summary", ""),
                    "issues": reviewer_result.get("issues", []),
                    "required_fixes": reviewer_result.get("required_fixes", []),
                    "unplanned_affected_components": reviewer_result.get(
                        "unplanned_affected_components",
                        [],
                    ),
                    "missing_tests": reviewer_result.get("missing_tests", []),
                    "boundary_violations": reviewer_result.get(
                        "boundary_violations",
                        [],
                    ),
                    "index_uncertainty": reviewer_result.get(
                        "index_uncertainty",
                        [],
                    ),
                    "review_evidence": source_evidence,
                },
            },
            event_type="final_integration_review_completed",
        )
        self.state_store.update_run_status(
            run_id,
            RunStatus.SUCCEEDED if approved else RunStatus.FAILED,
            failure_reason=None if approved else "Final reviewer rejected integrated work.",
            event_type=(
                "durable_run_succeeded"
                if approved
                else "durable_run_final_review_rejected"
            ),
        )
        return self.get_durable_report(run_id)

    def _parallel_final_runtime(
        self,
        workspace: Path,
        cancellation: CancellationToken,
        run_id: str,
    ):
        verifier = self.parallel_final_verifier
        reviewer = self.parallel_final_reviewer
        if verifier is not None and reviewer is not None:
            return verifier, reviewer
        config = self.config.with_overrides(
            workspace_dir=str(workspace), parallel_execution=False
        )
        factory = ModelProviderFactory(
            config, builders=dict(self.model_router.provider_factory.builders)
        )
        router = ModelRouter(
            config,
            provider_factory=factory,
            logger=RunLogger(log_dir=self.config.runs_path, run_id=run_id),
            usage_ledger=self.model_router.usage_ledger,
            sleeper=self.model_router.sleeper,
            jitter=self.model_router.jitter,
            runtime_trace=self._trace_for_run(run_id),
        )
        return (
            verifier or Verifier(config=config, cancellation=cancellation),
            reviewer or ReviewerAgent(config=config, model_router=router),
        )

    def _trace_runtime_call(
        self,
        run_id: str,
        span_type: TraceSpanType,
        name: str,
        function,
        *,
        capture: str,
        attributes: dict[str, Any] | None = None,
    ):
        return self._trace_for_run(run_id).call(
            span_type,
            name,
            function,
            attributes=attributes,
            capture=capture,
        )

    def _checkpoint_final_verifier(
        self,
        run_id: str,
        result: dict[str, Any],
        *,
        integrated: bool = False,
        source_evidence: dict[str, Any] | None = None,
    ) -> None:
        tasks = self.state_store.list_tasks(run_id)
        completed = sorted(
            task.task_id
            for task in tasks
            if task.status == TaskStatus.SUCCEEDED
        )
        self._trace_for_run(run_id).replay_checkpoint(
            "verifier_completed",
            (
                "integration-verifier-completed"
                if integrated
                else "final-verifier-completed"
            ),
            completed_task_ids=completed,
            durable_state={
                "passed": bool(result.get("passed")),
                "exit_code": result.get("exit_code"),
                "integrated": integrated,
                "candidate_identity_sha256": (
                    source_evidence.get("candidate", {}).get("identity_sha256")
                    if isinstance(source_evidence, dict)
                    and isinstance(source_evidence.get("candidate"), dict)
                    else (
                        source_evidence.get("candidate_state_sha256")
                        if isinstance(source_evidence, dict)
                        else None
                    )
                ),
            },
        )

    def _checkpoint_integration(
        self,
        run_id: str,
        *,
        base_commit: str,
        integration_commit: str,
    ) -> None:
        tasks = self.state_store.list_tasks(run_id)
        completed = sorted(
            task.task_id
            for task in tasks
            if task.status == TaskStatus.SUCCEEDED
        )
        self._trace_for_run(run_id).replay_checkpoint(
            "integration_completed",
            "integration-completed",
            completed_task_ids=completed,
            durable_state={
                "base_commit": base_commit,
                "integration_commit": integration_commit,
            },
            base_commit=base_commit,
        )

    def _review_with_context(
        self,
        *,
        run_id: str,
        cancellation: CancellationToken,
        user_task: str,
        plan: dict[str, Any],
        git_diff: str,
        test_output: str | None,
        changes: RepositoryChangeSet,
        reviewer=None,
        analysis_artifacts: list[dict[str, Any]] | None = None,
        review_evidence: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with model_request_context(
            run_id=run_id,
            cancellation=cancellation,
        ):
            return self._call_reviewer(
                user_task=user_task,
                plan=plan,
                git_diff=git_diff,
                test_output=test_output,
                changes=changes,
                reviewer=reviewer,
                analysis_artifacts=analysis_artifacts,
                review_evidence=review_evidence,
            )

    def _finalize_parallel_git(self, run_id: str) -> ExecutionReport:
        run = self.state_store.get_run(run_id)
        git_options = run.metadata.get("git", {})
        parallel = run.metadata.get("parallel_execution", {})
        if not isinstance(git_options, dict) or not isinstance(parallel, dict):
            return self.get_durable_report(run_id)
        if not git_options.get("requested"):
            return self.get_durable_report(run_id)
        if run.verifier_status != "passed" or run.reviewer_status != "approved":
            return self.get_durable_report(run_id)
        integration_commit = parallel.get("integration_commit")
        if not isinstance(integration_commit, str) or not integration_commit:
            self.state_store.update_run_details(
                run_id,
                finalization_error="Parallel run has no persisted integration commit.",
                event_type="git_finalization_blocked",
            )
            return self.get_durable_report(run_id)
        branch = parallel.get("final_branch")
        if git_options.get("create_branch") and not branch:
            branch = git_options.get("branch_name") or generate_branch_name(
                run.original_task
            )
            existing_commit = self.git_repository.branch_commit(branch)
            if existing_commit is not None and existing_commit != integration_commit:
                self.state_store.update_run_details(
                    run_id,
                    finalization_error=(
                        f"Branch '{branch}' already exists at an unrelated commit."
                    ),
                    event_type="branch_creation_failed",
                )
                return self.get_durable_report(run_id)
            if existing_commit is None:
                try:
                    self.git_repository.create_branch_at(branch, integration_commit)
                except GitRepositoryError as exc:
                    self.state_store.update_run_details(
                        run_id,
                        finalization_error=str(exc),
                        event_type="branch_creation_failed",
                    )
                    return self.get_durable_report(run_id)
            parallel = {**parallel, "final_branch": branch}
            self.state_store.update_run_details(
                run_id,
                metadata_updates={"parallel_execution": parallel},
                event_type="branch_created",
            )
        if git_options.get("commit_changes") and not run.commit_identifier:
            self.state_store.update_run_details(
                run_id,
                commit_identifier=integration_commit,
                event_type="integration_commit_published",
            )
        run = self.state_store.get_run(run_id)
        if not git_options.get("open_pr") or run.pr_url:
            return self.get_durable_report(run_id)
        if self._has_unresolved_pr_creation(run_id):
            return self.get_durable_report(run_id)
        if not branch:
            self.state_store.update_run_details(
                run_id,
                finalization_error=(
                    "Parallel PR creation requires --create-branch so the verified "
                    "integration commit has an explicit user-facing ref."
                ),
                event_type="pr_creation_failed",
            )
            return self.get_durable_report(run_id)
        title = generate_commit_message(run.original_task, run.changed_files)
        body = build_pr_body(
            user_task=run.original_task,
            planner_summary=self._planner_summary(run.planner_output),
            verifier_result={"passed": True, "command": [], "reason": "Integrated run"},
            reviewer_result={"approved": True, "summary": "Integrated run approved"},
            changed_files=run.changed_files,
            test_command=None,
        )
        try:
            self.state_store.record_event(
                run_id,
                "pr_creation_started",
                {"base": git_options.get("pr_base", "main"), "head": branch},
            )
            self.git_repository.push_branch(branch)
            pr_result = self.pr_client.create_pr(
                title=title,
                body=body,
                base=git_options.get("pr_base", "main"),
                head=branch,
            )
        except Exception as exc:
            self.state_store.update_run_details(
                run_id,
                finalization_error=str(exc),
                event_type="pr_creation_outcome_unknown",
            )
            return self.get_durable_report(run_id)
        if pr_result.startswith("http"):
            self.state_store.update_run_details(
                run_id,
                pr_url=pr_result,
                event_type="pr_created",
                clear_finalization_error=True,
            )
        else:
            self.state_store.update_run_details(
                run_id, finalization_error=pr_result, event_type="pr_creation_failed"
            )
        return self.get_durable_report(run_id)

    def _verify_final(self, run_id: str) -> dict[str, Any]:
        try:
            return self._verify_final_candidate(run_id)
        except VerifierContinuationError as exc:
            return {"passed": False, "status": "unavailable", "reason": str(exc)}

    def _verify_final_candidate(self, run_id: str) -> dict[str, Any]:
        verify = self.verifier.verify
        task_id = self._final_tool_task_id(run_id)
        invocation_key = "final-run"
        expected_command_sha256 = None
        evidence = self._latest_managed_verification_evidence(run_id)
        if evidence is not None:
            source_snapshot = getattr(
                self.git_repository,
                "review_source_snapshot",
                None,
            )
            current_source = source_snapshot() if source_snapshot is not None else None
            if current_source != evidence["source_snapshot"]:
                return {
                    "command": [],
                    "exit_code": None,
                    "passed": False,
                    "output": "",
                    "reason": (
                        "Review-eligible source changed after the last successful "
                        "managed verification."
                    ),
                    "status": "source_changed_after_verification",
                }
            task_id = evidence["task_id"]
            invocation_key = evidence["invocation_key"]
            expected_command_sha256 = evidence["command_sha256"]
        with build_managed_tool_runtime(
            workspace=self.workspace,
            state_store=self.state_store,
            cancellation_registry=self._cancellation_registry_for_use(),
            mcp_server_configs=self.config.mcp_server_configs,
            mcp_run_id=run_id,
            runtime_trace=self._trace_for_run(run_id),
        ) as tool_runtime:
            tool_runtime.recover_run(run_id)
            return self._call_with_supported_arguments(
                verify,
                {
                    "require_command": True,
                    "tool_runtime": tool_runtime,
                    "run_id": run_id,
                    "task_id": task_id,
                    "invocation_key": invocation_key,
                    "workspace_trusted": True,
                    "provider_consented": True,
                    "expected_command_sha256": expected_command_sha256,
                },
            )

    def _latest_managed_verification_evidence(
        self,
        run_id: str,
    ) -> dict[str, Any] | None:
        for task in reversed(self.state_store.list_tasks(run_id)):
            if (
                task.status != TaskStatus.SUCCEEDED
                or task.spec.execution_kind != TaskExecutionKind.IMPLEMENTATION
            ):
                continue
            for attempt in reversed(
                self.state_store.list_attempts(run_id, task.task_id)
            ):
                if attempt.status != AttemptStatus.SUCCEEDED:
                    continue
                evidence = attempt.metadata.get("verification_evidence")
                key = f"attempt-{attempt.attempt_number}"
                expected_id = verifier_invocation_id(run_id, task.task_id, key)
                invalid = VerifierContinuationError(
                    "Managed verification evidence is incomplete or inconsistent."
                )
                if not isinstance(evidence, dict) or not evidence.get("invocation_id"):
                    # Custom executors may have no managed invocation. Never fall
                    # through to a second execution if its evidence went missing.
                    try:
                        self.state_store.get_tool_invocation(run_id, expected_id)
                    except ToolInvocationNotFoundError:
                        return None
                    raise invalid
                proof = evidence.get("verification")
                if not isinstance(proof, dict):
                    raise invalid
                try:
                    record = self.state_store.get_tool_invocation(run_id, expected_id)
                except StateStoreError as exc:
                    raise invalid from exc
                persisted = (
                    record.safe_result.structured_output.get("verification")
                    if record.safe_result is not None else None
                )
                if (
                    evidence.get("status") != "passed"
                    or not isinstance(persisted, dict)
                    or persisted.get("passed") is not True
                    or persisted.get("skipped") is not False
                    or proof.get("summary_format") != persisted.get("summary_format")
                    or not isinstance(proof.get("test_counts"), dict)
                    or sha256_json(proof["test_counts"]) != sha256_json(persisted.get("test_counts"))
                    or proof.get("execution_status") != ToolInvocationStatus.SUCCEEDED.value
                    or type(proof.get("exit_code")) is not int or proof["exit_code"] != 0
                    or not isinstance(evidence.get("candidate_identity_sha256"), str)
                    or len(evidence["candidate_identity_sha256"]) != 64
                    or evidence.get("task_id") != task.task_id
                    or evidence.get("attempt_id") != attempt.attempt_id
                    or evidence.get("invocation_key") != key
                    or evidence.get("invocation_id") != expected_id
                    or evidence.get("invocation_revision") != record.invocation_revision
                    or record.status != ToolInvocationStatus.SUCCEEDED
                    or record.safe_result is None
                    or proof.get("result_sha256") != sha256_json(
                        record.safe_result.model_dump(mode="json")
                    )
                    or proof.get("invocation_id") != expected_id
                    or proof.get("invocation_revision") != record.invocation_revision
                    or proof.get("candidate_identity_sha256") != evidence.get("candidate_identity_sha256")
                    or proof.get("outcome") != "passed"
                    or proof.get("command_sha256") != evidence.get("command_sha256")
                    or not isinstance(evidence.get("command_sha256"), str)
                    or not isinstance(evidence.get("source_snapshot"), dict)
                ):
                    raise invalid
                return evidence
        return None

    def _requires_final_verification(self, run_id: str) -> bool:
        return any(
            task.spec.execution_kind == TaskExecutionKind.IMPLEMENTATION
            for task in self.state_store.list_tasks(run_id)
        )

    @staticmethod
    def _analysis_final_verifier_result() -> dict[str, Any]:
        return {
            "command": [],
            "exit_code": None,
            "passed": True,
            "output": None,
            "reason": "All durable tasks are explicit analysis tasks.",
            "status": "not_applicable",
            "skipped": True,
        }

    def _analysis_artifacts_for_review(
        self,
        run_id: str,
    ) -> list[dict[str, Any]]:
        latest: dict[str, tuple[int, Any]] = {}
        for artifact in self.state_store.load_snapshot(run_id).artifacts:
            if artifact.artifact_type != "analysis_summary" or not artifact.task_id:
                continue
            attempt_number = int(artifact.metadata.get("attempt_number") or 0)
            previous = latest.get(artifact.task_id)
            if previous is None or attempt_number > previous[0]:
                latest[artifact.task_id] = (attempt_number, artifact)

        values: list[dict[str, Any]] = []
        remaining_chars = 16_000
        for task_id in sorted(latest)[:16]:
            if remaining_chars <= 0:
                break
            artifact = latest[task_id][1]
            summary = str(artifact.metadata.get("summary") or "")[:remaining_chars]
            remaining_chars -= len(summary)
            values.append(
                {
                    "task_id": task_id[:128],
                    "identifier": artifact.identifier[:128],
                    "summary": summary,
                    "truncated": bool(artifact.metadata.get("truncated")),
                }
            )
        return values

    def _final_tool_task_id(self, run_id: str) -> str:
        tasks = self.state_store.list_tasks(run_id)
        if not tasks:
            raise StateStoreError(
                "Final verification requires at least one persisted task."
            )
        return tasks[-1].task_id

    @staticmethod
    def _call_with_supported_arguments(callable_object, arguments):
        parameters = inspect.signature(callable_object).parameters.values()
        if any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in parameters
        ):
            return callable_object(**arguments)
        supported = {parameter.name for parameter in parameters}
        return callable_object(
            **{
                name: value
                for name, value in arguments.items()
                if name in supported
            }
        )

    def _validate_workspace_repository(self):
        validate = getattr(self.git_repository, "validate_workspace", None)
        if validate is not None:
            return validate()
        if not self.git_repository.is_git_repo():
            raise GitRepositoryError("Workspace is not a git repository.")
        return self.workspace

    def _finalize_durable_git(self, run_id: str) -> ExecutionReport:
        run = self.state_store.get_run(run_id)
        git_options = run.metadata.get("git", {})
        if not git_options.get("requested"):
            return self.get_durable_report(run_id)
        if run.status != RunStatus.SUCCEEDED:
            return self.get_durable_report(run_id)
        if run.verifier_status != "passed" or run.reviewer_status != "approved":
            self.state_store.update_run_details(
                run_id,
                finalization_error=(
                    "Git finalization blocked because verifier and reviewer status "
                    "are not both successful."
                ),
                event_type="git_finalization_blocked",
            )
            return self.get_durable_report(run_id)

        final_review = run.metadata.get("final_review", {})
        review_evidence = (
            final_review.get("review_evidence", {})
            if isinstance(final_review, dict)
            else {}
        )
        expected_candidate = (
            review_evidence.get("candidate")
            if isinstance(review_evidence, dict)
            else None
        )
        review_baseline = run.metadata.get("workspace_review_baseline")
        if (
            isinstance(expected_candidate, dict)
            and not self._cumulative_candidate_is_current(
                self.git_repository,
                review_baseline,
                expected_candidate,
            )
        ):
            self.state_store.update_run_details(
                run_id,
                reviewer_status="invalidated",
                finalization_error=(
                    "Review-eligible source changed after final approval; commit and "
                    "PR creation were blocked."
                ),
                metadata_updates={
                    "git_finalization_source_identity": {
                        "status": "mismatch",
                        "candidate_identity_sha256": expected_candidate.get(
                            "identity_sha256"
                        ),
                    }
                },
                event_type="git_finalization_source_identity_mismatch",
            )
            return self.get_durable_report(run_id)

        changed_files = run.changed_files
        changes = self._repository_changes(changed_files)
        current_changes = set(self.git_repository.changed_files())
        pending_files = [
            path for path in changes.commit_files if path in current_changes
        ]
        self.state_store.update_run_details(
            run_id,
            changed_files=changed_files,
            event_type="changed_files_detected",
        )
        run = self.state_store.get_run(run_id)
        commit_identifier = run.commit_identifier

        if git_options.get("commit_changes") and not commit_identifier:
            if pending_files:
                message = generate_commit_message(run.original_task, pending_files)
                self.state_store.record_event(
                    run_id,
                    "commit_creation_started",
                    {"message": message, "changed_file_count": len(pending_files)},
                )
                try:
                    commit_identifier = self._commit_changed_files(
                        message,
                        pending_files,
                    )
                except GitRepositoryError as exc:
                    self.state_store.update_run_details(
                        run_id,
                        finalization_error=str(exc),
                        event_type="commit_creation_outcome_unknown",
                    )
                    return self.get_durable_report(run_id)
            else:
                current_head = self.git_repository.head_commit(short=False)
                initial_head = git_options.get("initial_head")
                if (
                    initial_head
                    and current_head != initial_head
                    and self._has_unresolved_commit_creation(run_id)
                ):
                    # A crash may occur after git commit succeeds but before SQLite
                    # records the identifier. A moved clean HEAD is reconciled rather
                    # than creating a duplicate commit.
                    commit_identifier = current_head
                else:
                    self.state_store.update_run_details(
                        run_id,
                        finalization_error=(
                            "No relevant changed files are available to commit; "
                            "generated and ignored artifacts were skipped."
                        ),
                        event_type="commit_creation_skipped",
                    )
                    return self.get_durable_report(run_id)

            result_commit = self.git_repository.head_commit(short=False)
            revision_metadata = None
            initial_head = git_options.get("initial_head")
            if isinstance(initial_head, str) and initial_head:
                revision_metadata = {
                    "repository_revisions": {
                        "base_commit": initial_head,
                        "result_commit": result_commit,
                    }
                }
            self.state_store.update_run_details(
                run_id,
                commit_identifier=commit_identifier,
                metadata_updates=revision_metadata,
                event_type="commit_created",
                clear_finalization_error=True,
            )

        run = self.state_store.get_run(run_id)
        if not git_options.get("open_pr") or run.pr_url:
            return self.get_durable_report(run_id)
        if not git_options.get("commit_changes") or not run.commit_identifier:
            self.state_store.update_run_details(
                run_id,
                finalization_error="PR creation requires a successful commit.",
                event_type="pr_creation_failed",
            )
            return self.get_durable_report(run_id)

        if self._has_unresolved_pr_creation(run_id):
            self.state_store.update_run_details(
                run_id,
                finalization_error=(
                    "A previous PR creation attempt has an unknown outcome. "
                    "Inspect the remote before retrying to avoid a duplicate PR."
                ),
                event_type="pr_creation_recovery_blocked",
            )
            return self.get_durable_report(run_id)

        branch = git_options.get("branch") or self.git_repository.current_branch()
        title = generate_commit_message(run.original_task, changes.commit_files)
        body = build_pr_body(
            user_task=run.original_task,
            planner_summary=self._planner_summary(run.planner_output),
            verifier_result={"passed": True, "command": [], "reason": "Durable run"},
            reviewer_result={"approved": True, "summary": "Durable tasks approved"},
            changed_files=changes.commit_files,
            test_command=None,
        )
        self.state_store.record_event(
            run_id,
            "pr_creation_started",
            {"base": git_options.get("pr_base", "main"), "head": branch},
        )
        try:
            self.git_repository.push_branch(branch)
            pr_result = self.pr_client.create_pr(
                title=title,
                body=body,
                base=git_options.get("pr_base", "main"),
                head=branch,
            )
        except Exception as exc:
            self.state_store.update_run_details(
                run_id,
                finalization_error=str(exc),
                event_type="pr_creation_outcome_unknown",
            )
            return self.get_durable_report(run_id)

        if not pr_result.startswith("http"):
            self.state_store.update_run_details(
                run_id,
                finalization_error=pr_result,
                event_type="pr_creation_failed",
            )
            return self.get_durable_report(run_id)
        self.state_store.update_run_details(
            run_id,
            pr_url=pr_result,
            event_type="pr_created",
            clear_finalization_error=True,
        )
        return self.get_durable_report(run_id)

    def _commit_changed_files(self, message: str, changed_files: list[str]) -> str:
        commit = self.git_repository.commit
        if "paths" in inspect.signature(commit).parameters:
            return commit(message, paths=changed_files)
        return commit(message)

    def _repository_changes(self, paths: list[str]) -> RepositoryChangeSet:
        if not paths:
            return RepositoryChangeSet(
                changed_files=[],
                relevant_files=[],
                generated_files=[],
                ignored_files=[],
                tracked_generated_files=[],
                review_files=[],
                review_excluded_files=[],
                commit_files=[],
            )
        change_set = getattr(self.git_repository, "change_set", None)
        if change_set is not None:
            return change_set(paths)
        return RepositoryChangeSet(
            changed_files=paths,
            relevant_files=paths,
            generated_files=[],
            ignored_files=[],
            tracked_generated_files=[],
            review_files=paths,
            review_excluded_files=[],
            commit_files=paths,
        )

    def _all_changed_files(self) -> list[str]:
        all_changed = getattr(self.git_repository, "all_changed_files", None)
        try:
            if all_changed is not None:
                return all_changed()
            return self.git_repository.changed_files()
        except WorkspaceRepositoryMismatch:
            raise
        except GitRepositoryError:
            return []

    def _fallback_review_diff(self, changes: RepositoryChangeSet) -> str:
        full_diff = getattr(self.git_repository, "full_diff", None)
        if full_diff is not None:
            try:
                return full_diff(max_chars=30_000, paths=changes.review_files)
            except WorkspaceRepositoryMismatch:
                raise
            except GitRepositoryError:
                pass
        return self.git.git_diff()

    @staticmethod
    def _cumulative_review_candidate(
        repository,
        baseline: Any,
    ) -> dict[str, Any] | None:
        capture = getattr(repository, "review_candidate", None)
        if capture is None or not isinstance(baseline, dict):
            return None
        candidate = capture(baseline)
        if not isinstance(candidate, dict):
            raise GitRepositoryError(
                "Repository returned an invalid cumulative review candidate."
            )
        return candidate

    @classmethod
    def _cumulative_candidate_is_current(
        cls,
        repository,
        baseline: Any,
        expected: dict[str, Any] | None,
    ) -> bool:
        if expected is None:
            return True
        try:
            current = cls._cumulative_review_candidate(repository, baseline)
        except GitRepositoryError:
            return False
        return bool(
            isinstance(current, dict)
            and current.get("identity_sha256") == expected.get("identity_sha256")
            and current.get("tree_id") == expected.get("tree_id")
            and current.get("source_snapshot") == expected.get("source_snapshot")
        )

    def _final_review_evidence(
        self,
        run_id: str,
        baseline: Any,
        candidate: dict[str, Any] | None,
        changes: RepositoryChangeSet,
    ) -> dict[str, Any]:
        task_baselines = []
        for task in self.state_store.list_tasks(run_id):
            attempts = self.state_store.list_attempts(run_id, task.task_id)
            if not attempts:
                continue
            raw = attempts[-1].metadata.get("repository_baselines")
            if not isinstance(raw, dict):
                continue
            task_baseline = raw.get("task", {})
            attempt_baseline = raw.get("attempt", {})
            task_baselines.append(
                {
                    "task_id": task.task_id,
                    "attempt_number": attempts[-1].attempt_number,
                    "task_baseline_identity_sha256": (
                        task_baseline.get("identity_sha256")
                        if isinstance(task_baseline, dict)
                        else None
                    ),
                    "attempt_baseline_identity_sha256": (
                        attempt_baseline.get("identity_sha256")
                        if isinstance(attempt_baseline, dict)
                        else None
                    ),
                    "retry_workspace": raw.get("retry_workspace"),
                }
            )
        packet = {
            "schema_version": 1,
            "diff_scope": "cumulative_run",
            "changed_files": changes.changed_files,
            "review_files": changes.review_files,
            "commit_eligible_files": changes.commit_files,
            "run_baseline": (
                {
                    "identity_sha256": baseline.get("identity_sha256"),
                    "state_sha256": baseline.get("state_sha256"),
                    "head_commit": baseline.get("head_commit"),
                    "tree_id": baseline.get("tree_id"),
                }
                if isinstance(baseline, dict)
                else None
            ),
            "candidate": (
                {
                    "identity_sha256": candidate.get("identity_sha256"),
                    "head_commit": candidate.get("head_commit"),
                    "tree_id": candidate.get("tree_id"),
                    "source_snapshot": candidate.get("source_snapshot", {}),
                }
                if isinstance(candidate, dict)
                else None
            ),
            "task_baselines": task_baselines[:512],
        }
        safe = sanitize_json(packet, max_chars=20_000)
        if not isinstance(safe, dict):
            raise GitRepositoryError("Final review evidence could not be bounded safely.")
        return safe

    def _fail_final_source_identity(
        self,
        run_id: str,
        changed_files: list[str],
        changes: RepositoryChangeSet,
        *,
        stage: str,
    ) -> ExecutionReport:
        message = (
            "Review-eligible source changed after final verification; final review "
            "and Git finalization were blocked."
        )
        self.state_store.update_run_details(
            run_id,
            verifier_status="source_changed_after_verification",
            reviewer_status="not_run",
            changed_files=changed_files,
            metadata_updates={
                "artifact_hygiene": changes.to_metadata(),
                "final_review": {
                    "required": True,
                    "status": "blocked_by_verification",
                    "summary": message,
                    "issues": [],
                    "required_fixes": [
                        "Re-run verification and review on one unchanged candidate state."
                    ],
                    "unplanned_affected_components": [],
                    "missing_tests": [],
                    "boundary_violations": [],
                    "index_uncertainty": [],
                    "source_identity_mismatch_stage": stage,
                },
            },
            event_type="final_review_source_identity_mismatch",
        )
        self.state_store.update_run_status(
            run_id,
            RunStatus.FAILED,
            failure_reason=message,
            event_type="durable_run_final_source_identity_failed",
        )
        return self.get_durable_report(run_id)

    def _call_reviewer(
        self,
        *,
        user_task: str,
        plan: dict[str, Any],
        git_diff: str,
        test_output: str | None,
        changes: RepositoryChangeSet,
        reviewer=None,
        intelligence_context: PlannerIntelligenceContext | None = None,
        task_id: str | None = None,
        analysis_artifacts: list[dict[str, Any]] | None = None,
        review_evidence: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        selected_reviewer = reviewer or self.reviewer
        if intelligence_context is None:
            intelligence_context = self._intelligence_context_for_plan(
                user_task,
                plan,
            )
        repository_intelligence = None
        if intelligence_context is not None:
            repository_intelligence = build_reviewer_intelligence(
                intelligence_context,
                plan,
                changes.review_files,
                task_id=task_id,
            ).render()
        arguments = {
            "user_task": user_task,
            "plan": plan,
            "git_diff": git_diff,
            "test_output": test_output,
            "relevant_changed_files": changes.relevant_files,
            "generated_artifacts": changes.generated_files,
            "ignored_files": changes.ignored_files,
            "tracked_generated_artifacts": changes.tracked_generated_files,
            "repository_intelligence": repository_intelligence,
            "analysis_artifacts": analysis_artifacts,
            "review_evidence": review_evidence,
        }
        parameters = inspect.signature(selected_reviewer.review).parameters.values()
        if not any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in parameters
        ):
            supported = {parameter.name for parameter in parameters}
            arguments = {
                name: value
                for name, value in arguments.items()
                if name in supported
            }
        return selected_reviewer.review(**arguments)

    def _call_coder(
        self,
        user_task: str,
        plan: dict[str, Any],
        *,
        reviewer_feedback: dict[str, Any] | None = None,
        cancellation: CancellationToken | None = None,
        intelligence_context: PlannerIntelligenceContext | None = None,
        task_id: str | None = None,
    ) -> str:
        repository_intelligence = None
        if intelligence_context is not None:
            repository_intelligence = build_coder_intelligence(
                intelligence_context,
                plan,
                task_id=task_id,
            ).render()
        arguments = {
            "user_task": user_task,
            "plan": plan,
            "reviewer_feedback": reviewer_feedback,
            "cancellation": cancellation,
            "repository_intelligence": repository_intelligence,
        }
        parameters = inspect.signature(self.coder.execute).parameters.values()
        if not any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in parameters
        ):
            supported = {parameter.name for parameter in parameters}
            arguments = {
                name: value
                for name, value in arguments.items()
                if name in supported
            }
        return self.coder.execute(**arguments)

    @staticmethod
    def _checkpoint_optional(
        cancellation: CancellationToken | None,
        stage: str,
    ) -> None:
        if cancellation is not None:
            cancellation.checkpoint("orchestrator", stage=stage)

    def _has_unresolved_pr_creation(self, run_id: str) -> bool:
        return self._has_unresolved_external_event(
            run_id,
            started="pr_creation_started",
            resolved={"pr_created", "pr_creation_failed"},
        )

    def _has_unresolved_commit_creation(self, run_id: str) -> bool:
        return self._has_unresolved_external_event(
            run_id,
            started="commit_creation_started",
            resolved={"commit_created"},
        )

    def _has_unresolved_external_event(
        self,
        run_id: str,
        *,
        started: str,
        resolved: set[str],
    ) -> bool:
        events = self.state_store.list_events(run_id)
        last_started = max(
            (
                event["event_id"]
                for event in events
                if event["event_type"] == started
            ),
            default=0,
        )
        last_resolved = max(
            (
                event["event_id"]
                for event in events
                if event["event_type"] in resolved
            ),
            default=0,
        )
        return last_started > last_resolved

    def _git_workflow_requested(self) -> bool:
        return self.create_branch or self.commit_changes or self.open_pr

    def _prepare_git_workflow(self, user_task: str) -> str | None:
        if not self._git_workflow_requested():
            return None

        is_repo = self.git_repository.is_git_repo()
        current_branch = self.git_repository.current_branch() if is_repo else None
        self.logger.log(
            "git_repo_checked",
            {
                "is_git_repo": is_repo,
                "current_branch": current_branch,
            },
        )

        if not is_repo:
            raise GitRepositoryError("Workspace is not a git repository.")

        if not self.create_branch:
            return current_branch

        if (
            self.git_repository.has_uncommitted_changes()
            and not self.allow_existing_changes
        ):
            raise GitRepositoryError(
                "Cannot create branch with existing uncommitted changes."
            )

        branch = self.branch_name or generate_branch_name(user_task)
        message = self.git_repository.create_branch(branch)
        self.logger.log(
            "branch_created",
            {
                "branch": branch,
                "message": message,
            },
        )
        return branch

    def _finalize_git_workflow(
        self,
        *,
        user_task: str,
        plan: dict[str, Any],
        verifier_result: dict[str, Any],
        reviewer_result: dict[str, Any],
        approved: bool,
        git_branch: str | None,
    ) -> tuple[list[str], str | None, str | None, str | None]:
        if not self._git_workflow_requested():
            return [], None, None, None

        changed_files = self._all_changed_files()
        changes = self._repository_changes(changed_files)
        self.logger.log("changed_files_detected", {"files": changed_files})

        if not approved or not verifier_result.get("passed"):
            return changed_files, None, None, None

        commit_hash = None
        if self.commit_changes:
            if not changes.commit_files:
                raise GitRepositoryError(
                    "No relevant changed files are available to commit; generated "
                    "and ignored artifacts were skipped."
                )
            message = generate_commit_message(user_task, changes.commit_files)
            commit_hash = self._commit_changed_files(message, changes.commit_files)
            self.logger.log(
                "commit_created",
                {
                    "commit_hash": commit_hash,
                    "message": message,
                },
            )

        if not self.open_pr:
            return changed_files, commit_hash, None, None

        if not self.commit_changes or not commit_hash:
            error = "PR creation requires a successful commit."
            self.logger.log("pr_creation_failed", {"error": error})
            return changed_files, commit_hash, None, error

        branch = git_branch or self.git_repository.current_branch()
        title = generate_commit_message(user_task, changes.commit_files)
        body = build_pr_body(
            user_task=user_task,
            planner_summary=self._planner_summary(plan),
            verifier_result=verifier_result,
            reviewer_result=reviewer_result,
            changed_files=changes.commit_files,
            test_command=verifier_result.get("command"),
        )

        self.logger.log("pr_creation_started", {"base": self.pr_base, "head": branch})

        try:
            self.git_repository.push_branch(branch)
            pr_result = self.pr_client.create_pr(
                title=title,
                body=body,
                base=self.pr_base,
                head=branch,
            )
        except Exception as exc:
            error = str(exc)
            self.logger.log("pr_creation_failed", {"error": error})
            return changed_files, commit_hash, None, error

        if pr_result.startswith("http"):
            self.logger.log("pr_created", {"url": pr_result})
            return changed_files, commit_hash, pr_result, None

        self.logger.log("pr_creation_failed", {"error": pr_result})
        return changed_files, commit_hash, None, pr_result

    def _build_context_pack(self, user_task: str) -> str:
        self.logger.log("repo_scan_started", {})
        scan_result = self.scanner.scan()
        self.logger.log(
            "repo_scan_finished",
            {
                "files": len(scan_result.get("files", [])),
                "directories": len(scan_result.get("directories", [])),
                "detected_languages": scan_result.get("detected_languages", []),
                "detected_frameworks": scan_result.get("detected_frameworks", []),
            },
        )

        test_detection = self.test_detector.detect()
        self.logger.log("test_command_detected", test_detection)

        context_pack = self.context_builder.build(
            scan_result,
            test_detection,
            user_task=user_task,
        )
        self.logger.log(
            "context_pack_created",
            {
                "chars": len(context_pack),
            },
        )
        return context_pack

    def _planner_context(
        self,
        user_task: str,
    ) -> tuple[str, PlannerIntelligenceContext | None]:
        context_pack = self._build_context_pack(user_task)
        if self.intelligence_source is None:
            return context_pack, None
        intelligence = self.intelligence_source.planner_context(user_task)
        if intelligence is None:
            self.logger.log(
                "planner_intelligence_unavailable",
                {"reason": "source_returned_no_context"},
            )
            return context_pack, None
        if not isinstance(intelligence, PlannerIntelligenceContext):
            raise TypeError(
                "Planner intelligence sources must return "
                "PlannerIntelligenceContext or None."
            )
        self.logger.log(
            "planner_intelligence_context",
            intelligence.safe_metadata(),
        )
        self._cache_intelligence_context(intelligence)
        return (
            append_planner_intelligence(context_pack, intelligence),
            intelligence,
        )

    def _validate_planner_scope(
        self,
        plan: dict[str, Any],
        intelligence: PlannerIntelligenceContext | None,
    ) -> dict[str, Any]:
        if intelligence is None:
            unvalidated = dict(plan)
            intelligence_fields = (
                "targeted_files",
                "targeted_symbols",
                "expected_impacted_components",
                "proposed_tests",
                "architecture_constraints",
            )
            for field_name in intelligence_fields:
                unvalidated.pop(field_name, None)
            steps = unvalidated.get("steps")
            if isinstance(steps, list):
                unvalidated["steps"] = []
                for raw_step in steps:
                    if not isinstance(raw_step, dict):
                        unvalidated["steps"].append(raw_step)
                        continue
                    step = dict(raw_step)
                    for field_name in intelligence_fields:
                        step.pop(field_name, None)
                    unvalidated["steps"].append(step)
            for field_name in (
                "intelligence_snapshot_id",
                "intelligence_context_hash",
                "intelligence_warnings",
                "intelligence_scope_validated",
            ):
                unvalidated.pop(field_name, None)
            return unvalidated
        result = self.planner_scope_validator.validate(plan, intelligence)
        self.logger.log(
            "planner_intelligence_validated",
            {
                "context_hash": intelligence.context_hash,
                "snapshot_id": (
                    intelligence.snapshot.snapshot_id
                    if intelligence.snapshot is not None
                    else None
                ),
                "warning_count": len(result.warnings),
            },
        )
        return result.plan

    def _plan_durable(
        self,
        user_task: str,
        context_pack: str,
        intelligence: PlannerIntelligenceContext | None,
        cancellation: CancellationToken,
    ) -> dict[str, Any]:
        feedback: list[str] | None = None
        for attempt in range(1, 3):
            cancellation.checkpoint(
                "orchestrator",
                stage=f"before-planner-contract-attempt-{attempt}",
            )
            plan = self._call_with_supported_arguments(
                self.planner.plan,
                {
                    "user_task": user_task,
                    "context_pack": context_pack,
                    "contract_feedback": feedback,
                },
            )
            plan = PlannerOutput.model_validate(plan).model_dump(
                mode="json",
                exclude_none=True,
            )
            try:
                # Validate model-authored structured paths before optional
                # intelligence fields are filtered or normalized.
                TaskGraph.from_planner_output(
                    plan,
                    workspace=self.workspace,
                )
                plan = self._validate_planner_scope(plan, intelligence)
                graph = TaskGraph.from_planner_output(
                    plan,
                    workspace=self.workspace,
                )
                if self.config.parallel_execution:
                    analysis_tasks = [
                        task
                        for task in graph.tasks
                        if task.execution_kind.value == "analysis"
                    ]
                    if analysis_tasks:
                        raise PlanContractValidationError(
                            [
                                PlanContractIssue(
                                    "analysis_parallel_unsupported",
                                    task.task_id,
                                    "analysis tasks require sequential execution",
                                )
                                for task in analysis_tasks
                            ]
                        )
            except PlanContractValidationError as exc:
                self.logger.log(
                    "planner_contract_rejected",
                    {
                        "attempt": attempt,
                        **exc.safe_metadata(),
                    },
                )
                if attempt == 2:
                    raise
                feedback = exc.feedback()
                continue
            cancellation.checkpoint(
                "orchestrator",
                stage=f"after-planner-contract-attempt-{attempt}",
            )
            return plan
        raise AssertionError("bounded planner contract loop did not terminate")

    def _record_repository_intelligence_trace(
        self,
        runtime_trace: RuntimeTrace,
        user_task: str,
        intelligence: PlannerIntelligenceContext | None,
    ) -> None:
        if intelligence is None:
            return
        span = None
        try:
            evidence = build_repository_intelligence_trace_evidence(
                user_task,
                intelligence,
                private_roots=(self.workspace,),
            )
            span = runtime_trace.start_span(
                TraceSpanType.CUSTOM,
                "repository intelligence",
                attributes={
                    "component": REPOSITORY_INTELLIGENCE_COMPONENT,
                    "evidence_schema_version": evidence.schema_version,
                    "context_hash": evidence.context_hash,
                    "snapshot_id": (
                        evidence.snapshot.snapshot_id
                        if evidence.snapshot is not None
                        else None
                    ),
                    "context_plan_hash": evidence.context_plan_hash,
                    "impact_result_id": (
                        evidence.impact_result.result_id
                        if evidence.impact_result is not None
                        else None
                    ),
                    "test_selection_result_id": (
                        evidence.test_selection_result.result_id
                        if evidence.test_selection_result is not None
                        else None
                    ),
                },
            )
            query_input = runtime_trace.capture_json_input(
                span,
                "repository.intelligence.query",
                {
                    "search_query": evidence.search_query,
                    "search_query_sha256": evidence.search_query_sha256,
                },
            )
            evidence_output = runtime_trace.capture_json_output(
                span,
                "repository.intelligence.evidence",
                evidence.model_dump(mode="json"),
            )
            runtime_trace.finish_span(
                span,
                input_references=[query_input] if query_input is not None else [],
                output_references=(
                    [evidence_output] if evidence_output is not None else []
                ),
            )
        except Exception as exc:
            runtime_trace.fail_span(span, exc)
            runtime_trace.recording_failed("repository_intelligence", exc)

    def _intelligence_context_for_plan(
        self,
        user_task: str,
        plan: dict[str, Any],
    ) -> PlannerIntelligenceContext | None:
        expected_hash = plan.get("intelligence_context_hash")
        if not isinstance(expected_hash, str) or not expected_hash:
            return None
        with self._intelligence_guard:
            cached = self._intelligence_contexts.get(expected_hash)
            if cached is not None:
                self._intelligence_contexts.move_to_end(expected_hash)
        if cached is not None:
            return cached
        if self.intelligence_source is None:
            return None
        intelligence = self.intelligence_source.planner_context(user_task)
        if intelligence is None:
            return None
        if not isinstance(intelligence, PlannerIntelligenceContext):
            raise TypeError(
                "Planner intelligence sources must return "
                "PlannerIntelligenceContext or None."
            )
        if intelligence.context_hash != expected_hash:
            self.logger.log(
                "repository_intelligence_context_unavailable",
                {
                    "reason": "context_hash_mismatch",
                    "expected_context_hash": expected_hash,
                    "actual_context_hash": intelligence.context_hash,
                },
            )
            return None
        self._cache_intelligence_context(intelligence)
        return intelligence

    def _cache_intelligence_context(
        self,
        intelligence: PlannerIntelligenceContext,
    ) -> None:
        with self._intelligence_guard:
            self._intelligence_contexts[intelligence.context_hash] = intelligence
            self._intelligence_contexts.move_to_end(intelligence.context_hash)
            while len(self._intelligence_contexts) > 16:
                self._intelligence_contexts.popitem(last=False)

    def _review(
        self,
        user_task: str,
        plan: dict[str, Any],
        verifier_result: dict[str, Any],
        *,
        intelligence_context: PlannerIntelligenceContext | None = None,
    ) -> dict[str, Any]:
        self._checkpoint_optional(
            self._explicit_cancellation,
            "before-reviewer",
        )
        changed_files = self._all_changed_files()
        changes = self._repository_changes(changed_files)
        git_diff = self._fallback_review_diff(changes)
        with model_request_context(
            run_id=self.logger.run_id,
            cancellation=self._explicit_cancellation,
        ):
            reviewer_result = self._call_reviewer(
                user_task=user_task,
                plan=plan,
                git_diff=git_diff,
                test_output=verifier_result.get("output"),
                changes=changes,
                intelligence_context=intelligence_context,
            )
        self._checkpoint_optional(
            self._explicit_cancellation,
            "after-reviewer",
        )
        self.logger.log(
            "reviewer_output",
            {
                "approved": reviewer_result["approved"],
                "issue_count": len(reviewer_result.get("issues", [])),
                "summary_chars": len(reviewer_result.get("summary", "")),
                "required_fix_count": len(
                    reviewer_result.get("required_fixes", [])
                ),
            },
        )
        return reviewer_result

    def _final_summary(
        self,
        approved: bool,
        reviewer_result: dict[str, Any],
        verifier_result: dict[str, Any],
    ) -> str:
        review_summary = reviewer_result.get("summary", "No reviewer summary.")
        verifier_status = "passed" if verifier_result.get("passed") else "failed"

        if approved:
            return f"Approved by reviewer. Verification {verifier_status}. {review_summary}"

        return f"Reviewer rejected after retry. Verification {verifier_status}. {review_summary}"

    def _planner_summary(self, plan: dict[str, Any]) -> str:
        step_count = len(plan.get("steps", []))
        return f"{plan.get('goal', 'No goal')} ({step_count} steps)"


def _last_model_result(agent) -> dict[str, Any] | None:
    result = getattr(getattr(agent, "model", None), "last_result", None)
    return result.event_metadata() if result is not None else None


def _plan_log_metadata(plan: dict[str, Any]) -> dict[str, Any]:
    steps = plan.get("steps", [])
    return {
        "goal_chars": len(str(plan.get("goal", ""))),
        "step_count": len(steps) if isinstance(steps, list) else 0,
        "risks": [
            step.get("risk")
            for step in steps
            if isinstance(step, dict) and step.get("risk")
        ],
    }


def _verifier_log_metadata(result: dict[str, Any]) -> dict[str, Any]:
    output = result.get("output")
    return {
        "passed": bool(result.get("passed")),
        "command": result.get("command", []),
        "exit_code": result.get("exit_code"),
        "reason_chars": len(str(result.get("reason", ""))),
        "output_chars": len(output) if isinstance(output, str) else 0,
    }
