from __future__ import annotations

import json
import os
import time
from urllib.parse import parse_qs, urlsplit
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

try:
    from fastapi import FastAPI, Query, Request
    from fastapi.concurrency import run_in_threadpool
    from fastapi.exceptions import RequestValidationError
    from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
    from starlette.exceptions import HTTPException as StarletteHTTPException
except ImportError as exc:  # pragma: no cover - exercised by the CLI dependency test
    raise RuntimeError(
        'The control plane requires optional dependencies. Install "syndra[ide]".'
    ) from exc

from agentbus import __version__

if TYPE_CHECKING:
    from agentbus.onboarding.local import LocalOnboarding
from agentbus.config import AgentBusConfig
from agentbus.control.authentication import (
    BearerAuthenticator,
    safe_error_message,
    validate_origin,
)
from agentbus.control.errors import ControlPlaneError, ControlPlaneForbiddenError
from agentbus.control.event_stream import (
    ControlEventReader,
    parse_event_cursor,
    stream_events,
)
from agentbus.control.models import (
    API_PREFIX,
    ApprovalDecisionRequest,
    ApprovalDecisionResponse,
    ApprovalListResponse,
    AttemptListResponse,
    CancelResponse,
    CancellationLifecycle,
    ChangeListResponse,
    ComparisonCreateRequest,
    ComparisonResponse,
    DiffResponse,
    DemoWorkspaceRequest,
    DemoWorkspaceResponse,
    DoctorResponse,
    ErrorBody,
    ErrorResponse,
    FileContentResponse,
    HealthResponse,
    InfoResponse,
    McpServerCheckResponse,
    McpServerListResponse,
    ProviderCheckRequest,
    ProviderListResponse,
    ProviderSummary,
    ProvenanceResponse,
    RegressionFixtureCaptureRequest,
    RegressionFixtureCaptureResponse,
    ReplayAcceptedResponse,
    ReplayCancelResponse,
    ReplayCreateRequest,
    ReplayListResponse,
    ReplaySessionResponse,
    ResumeResponse,
    RunAcceptedResponse,
    RunActionRequest,
    RunCreateRequest,
    RunListResponse,
    RunReplayabilityResponse,
    RunReportResponse,
    RunSummary,
    StudioLaunchRequest,
    StudioLaunchResponse,
    SchedulerResponse,
    TaskListResponse,
    TraceArchiveExportResponse,
    TraceArchiveImportRequest,
    TraceArchiveImportResponse,
    TraceResponse,
    TraceSpanDetailResponse,
    TraceSpanListResponse,
    TraceVerificationResponse,
    ToolAuditListResponse,
    ToolDescriptorDetail,
    ToolInvocationCancelRequest,
    ToolInvocationCancelResponse,
    ToolInvocationDetail,
    ToolInvocationListResponse,
    ToolListResponse,
    ToolPolicyEvaluationRequest,
    ToolPolicyEvaluationResponse,
    ToolPolicyResponse,
    UsageResponse,
    WorkspaceValidationRequest,
    WorkspaceValidationResponse,
    WorkspaceContextPlanRequest,
    WorkspaceContextPlanResponse,
    WorkspaceGraphResponse,
    WorkspaceImpactRequest,
    WorkspaceImpactResponse,
    WorkspaceIndexActionRequest,
    WorkspaceIndexAttachRequest,
    WorkspaceIndexCancellationResponse,
    WorkspaceIndexCreateRequest,
    WorkspaceIndexMutationResponse,
    WorkspaceIndexStatusResponse,
    WorkspaceIndexVerificationResponse,
    WorkspaceSearchRequest,
    WorkspaceSearchResponse,
    WorkspaceSymbolResponse,
    WorkspaceTestsResponse,
    WorktreeListResponse,
)
from agentbus.control.replay_supervisor import BackgroundReplaySupervisor
from agentbus.control.services import ControlQueryService
from agentbus.control.supervisor import BackgroundRunSupervisor
from agentbus.control.studio import BrowserSessions, launch_browser_exchange, loopback_origin, studio_assets
from agentbus.control.admission import ControlAdmission, ControlAdmissionMiddleware
from agentbus.execution.engine import DurableExecutionEngine
from agentbus.execution.models import ApprovalOutcome
from agentbus.execution.state_store import (
    InvalidRunHistoryError, StateStoreBusyError, StateStoreError, SubmissionContextError,
)
from agentbus.git.repository import GitRepositoryError
from agentbus.mcp.server import AgentBusMcpServer
from agentbus.replay.session import ReplaySessionStatus
from agentbus.security.redaction import redact_text, sanitize_json
from agentbus.tools.descriptors import builtin_descriptors

MAX_REQUEST_BYTES = 1_000_000
MAX_VALIDATION_ISSUES = 50
MAX_VALIDATION_LOCATION_PARTS = 8
MAX_VALIDATION_TEXT_CHARS = 128


@dataclass(frozen=True)
class ControlAppContext:
    daemon_id: str
    host: str
    port: int
    started_at: datetime
    state_database: str


def create_app(
    *,
    token: str,
    query_service: ControlQueryService,
    supervisor: BackgroundRunSupervisor,
    context: ControlAppContext,
    replay_supervisor: BackgroundReplaySupervisor | None = None,
    shutdown_supervisor: bool = True,
    onboarding: LocalOnboarding | None = None,
):
    replay_supervisor = replay_supervisor or BackgroundReplaySupervisor(
        query_service
    )
    authenticator = BearerAuthenticator(token)
    browser_sessions = BrowserSessions(loopback_origin(context.host, context.port))
    event_reader = ControlEventReader(query_service.store)
    mcp_server = AgentBusMcpServer(
        query_service,
        supervisor,
        descriptor_provider=lambda: builtin_descriptors(
            workspace=query_service.config.workspace_dir,
            process_executables=("git", "pytest", "python"),
        ),
    )

    @asynccontextmanager
    async def lifespan(_app):
        yield
        if shutdown_supervisor:
            replay_supervisor.shutdown(wait=True)
            supervisor.shutdown(wait=True)

    app = FastAPI(
        title="Syndra Control Protocol",
        version="1.0",
        docs_url=None,
        redoc_url=None,
        responses={
            400: {"model": ErrorResponse, "description": "Invalid request"},
            403: {"model": ErrorResponse, "description": "Forbidden"},
            404: {"model": ErrorResponse, "description": "Not found"},
            409: {"model": ErrorResponse, "description": "Conflict"},
            413: {"model": ErrorResponse, "description": "Request too large"},
            422: {"model": ErrorResponse, "description": "Validation error"},
            500: {"model": ErrorResponse, "description": "Internal error"},
            503: {"model": ErrorResponse, "description": "Durable storage temporarily busy"},
        },
        lifespan=lifespan,
    )
    app.state.control_context = context
    app.state.query_service = query_service
    app.state.supervisor = supervisor
    app.state.replay_supervisor = replay_supervisor
    app.state.mcp_server = mcp_server
    app.state.last_activity = time.monotonic()
    app.state.browser_sessions = browser_sessions

    from agentbus.control.repair import repair_router
    from agentbus.repair.service import RepairError, RepairService

    app.state.customer_repair = None

    def customer_repair_service():
        if app.state.customer_repair is None:
            app.state.customer_repair = RepairService(query_service.config.state_directory_path / "customer-repair")
        return app.state.customer_repair

    app.include_router(repair_router(customer_repair_service))

    from agentbus.control.connected_repair import connected_repair_router
    from agentbus.repair.live.service import ConnectedRepairService

    def connected_repair_service():
        return ConnectedRepairService(customer_repair_service(), query_service.config.workspace_path, query_service.store)

    app.include_router(connected_repair_router(connected_repair_service))

    if onboarding:
        from agentbus.control.onboarding import onboarding_router

        app.include_router(onboarding_router(onboarding, browser_sessions.origin))

    @app.exception_handler(RepairError)
    async def repair_error_handler(_request: Request, exc: RepairError):
        return _error_json(JSONResponse, code=exc.code, message=str(exc), status_code=exc.status)

    def authenticate_local(request: Request) -> str:
        if request.headers.get("authorization") or not request.cookies.get("syndra_session"):
            authenticator.authenticate(request.headers)
            return "bearer"
        if request.headers.get("host") != urlsplit(browser_sessions.origin).netloc:
            raise ControlPlaneForbiddenError("Studio host does not match this daemon.")
        browser_sessions.authenticate(
            request.cookies.get("syndra_session"),
            origin=request.headers.get("origin"),
            fetch_site=request.headers.get("sec-fetch-site"),
            mutation=request.method not in {"GET", "HEAD", "OPTIONS"},
        )
        return "studio"

    @app.middleware("http")
    async def secure_local_request(request: Request, call_next):
        app.state.last_activity = time.monotonic()
        try:
            validate_origin(request.headers.get("origin"))
            length = request.headers.get("content-length")
            if length is not None and int(length) > MAX_REQUEST_BYTES:
                return _error_json(
                    JSONResponse,
                    code="request_too_large",
                    message="The request body exceeds the control-plane limit.",
                    status_code=413,
                )
            public_studio = request.url.path == "/studio" or (
                request.url.path.startswith("/studio/") and not request.url.path.startswith("/studio/session/")
            )
            public_exchange = request.url.path == "/studio/session/exchange"
            if request.url.path != "/health" and not public_studio and not public_exchange:
                authenticate_local(request)
            body_is_bounded = await _buffer_bounded_request_body(request)
        except (ControlPlaneError, ValueError) as exc:
            status_code = getattr(exc, "status_code", 400)
            return _error_json(
                JSONResponse,
                code=getattr(exc, "code", "invalid_request"),
                message=safe_error_message(exc),
                retryable=bool(getattr(exc, "retryable", False)),
                status_code=status_code,
            )
        if not body_is_bounded:
            return _error_json(
                JSONResponse,
                code="request_too_large",
                message="The request body exceeds the control-plane limit.",
                status_code=413,
            )
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.exception_handler(ControlPlaneError)
    async def control_error_handler(_request: Request, exc: ControlPlaneError):
        return _error_json(
            JSONResponse,
            code=exc.code,
            message=exc.safe_message,
            retryable=exc.retryable,
            details=sanitize_json(exc.details),
            status_code=exc.status_code,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(_request: Request, exc: RequestValidationError):
        return _error_json(
            JSONResponse,
            code="validation_error",
            message="The request did not match the control protocol.",
            details={"issues": _bounded_validation_issues(exc.errors())},
            status_code=422,
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(_request: Request, exc: StarletteHTTPException):
        code, message = _safe_http_error(exc.status_code)
        return _error_json(
            JSONResponse,
            code=code,
            message=message,
            status_code=exc.status_code,
            headers=exc.headers,
        )

    @app.exception_handler(SubmissionContextError)
    async def submission_context_error(_request: Request, exc: SubmissionContextError):
        return _error_json(JSONResponse, code="forbidden", message=str(exc), status_code=403)

    @app.exception_handler(StateStoreError)
    @app.exception_handler(GitRepositoryError)
    async def service_error_handler(_request: Request, exc: Exception):
        return _error_json(
            JSONResponse,
            code="control_service_error",
            message=safe_error_message(exc),
            status_code=409,
        )

    @app.exception_handler(InvalidRunHistoryError)
    async def history_error_handler(_request: Request, exc: InvalidRunHistoryError):
        return _error_json(
            JSONResponse, code="invalid_run_history", message=str(exc), status_code=400,
        )

    @app.exception_handler(StateStoreBusyError)
    async def storage_busy_handler(_request: Request, _exc: StateStoreBusyError):
        return _error_json(
            JSONResponse, code="state_store_busy",
            message="Durable storage is busy. Read the current run state before retrying an action.",
            retryable=True, status_code=503, headers={"Retry-After": "1"},
        )

    @app.exception_handler(Exception)
    async def unexpected_error_handler(_request: Request, exc: Exception):
        return _error_json(
            JSONResponse,
            code="internal_error",
            message="The control-plane request failed safely.",
            retryable=False,
            status_code=500,
        )

    @app.get("/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        return HealthResponse()

    @app.post(f"{API_PREFIX}/studio/launch", response_model=StudioLaunchResponse)
    def studio_launch(request: StudioLaunchRequest):
        if request.run_id:
            query_service.get_run(request.run_id)
        return StudioLaunchResponse(launch_url=launch_browser_exchange(browser_sessions, request.run_id))

    @app.post(f"{API_PREFIX}/studio/demo-workspaces", response_model=DemoWorkspaceResponse)
    def create_demo_workspace(request: DemoWorkspaceRequest):
        return query_service.create_demo_workspace(request.profile)

    @app.post("/studio/session/exchange", include_in_schema=False)
    async def studio_exchange(request: Request):
        if request.headers.get("host") != urlsplit(browser_sessions.origin).netloc:
            raise ControlPlaneForbiddenError("Studio host does not match this daemon.")
        if request.headers.get("content-type", "").split(";", 1)[0] != "application/x-www-form-urlencoded":
            raise ControlPlaneError("Invalid Studio exchange format.")
        body = await request.body()
        if len(body) > 2048:
            raise ControlPlaneError("Studio exchange exceeds limit.")
        try:
            values = parse_qs(body.decode("ascii"), strict_parsing=True, max_num_fields=1)
        except (ValueError, UnicodeDecodeError) as exc:
            raise ControlPlaneError("Invalid Studio exchange.") from exc
        if set(values) != {"code"} or len(values["code"]) != 1:
            raise ControlPlaneError("Invalid Studio exchange.")
        session, destination = browser_sessions.redeem(values["code"][0], request.headers.get("origin"))
        response = RedirectResponse(destination, status_code=303)
        response.set_cookie("syndra_session", session, httponly=True, samesite="strict", max_age=7200, path="/")
        return response

    @app.post("/studio/session/logout", include_in_schema=False)
    def studio_logout(request: Request):
        browser_sessions.logout(request.cookies.get("syndra_session"))
        response = Response(status_code=204)
        response.delete_cookie("syndra_session", path="/")
        return response

    @app.get("/studio", include_in_schema=False)
    def studio_root():
        return RedirectResponse("/studio/")

    @app.get("/studio/{asset_path:path}", include_in_schema=False)
    def studio_asset(asset_path: str):
        root = studio_assets()
        candidate = (root / (asset_path or "index.html")).resolve()
        if not candidate.is_relative_to(root) or not candidate.is_file() or candidate.is_symlink():
            return Response(status_code=404)
        response = FileResponse(candidate)
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; form-action 'self'; base-uri 'self'"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get(f"{API_PREFIX}/info", response_model=InfoResponse)
    async def info() -> InfoResponse:
        return InfoResponse(
            agentbus_version=__version__,
            daemon_id=context.daemon_id,
            pid=os.getpid(),
            host=context.host,
            port=context.port,
            started_at=context.started_at,
            state_database=context.state_database,
            capabilities=[
                *(["first-launch-onboarding"] if onboarding else []),
                "runs",
                "durable-resume",
                "cancellation",
                "sse-replay",
                "approvals",
                "repository-diffs",
                "tool-runtime",
                "tool-policy",
                "tool-audit",
                "tool-cancellation",
                "mcp",
                "mcp-diagnostics",
                "execution-traces",
                "run-provenance",
                "replayability",
                "managed-offline-replay",
                "trace-comparison",
                "trace-archives",
                "regression-fixtures",
                "repository-intelligence",
                "repository-index-cancellation",
            ],
        )

    @app.post("/mcp")
    async def mcp(request: Request):
        content_type = request.headers.get("content-type", "").split(";", 1)[0]
        if content_type.lower() != "application/json":
            return _error_json(
                JSONResponse,
                code="invalid_content_type",
                message="MCP requests require application/json.",
                status_code=415,
            )
        try:
            payload = json.loads(
                await request.body(),
                parse_constant=lambda _value: _reject_nonfinite_json(),
            )
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            response = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error"},
            }
            return JSONResponse(content=response)
        response = await run_in_threadpool(mcp_server.handle,
            payload,
            protocol_version=request.headers.get("MCP-Protocol-Version"),
            require_protocol_header=True,
        )
        if response is None:
            return Response(status_code=202)
        return JSONResponse(content=response)

    @app.post(
        f"{API_PREFIX}/workspaces/validate",
        response_model=WorkspaceValidationResponse,
    )
    def validate_workspace(
        request: WorkspaceValidationRequest,
    ) -> WorkspaceValidationResponse:
        return query_service.workspace_service.validate(request)

    @app.post(
        f"{API_PREFIX}/workspaces/index",
        response_model=WorkspaceIndexMutationResponse,
        status_code=201,
    )
    def build_workspace_index(
        request: WorkspaceIndexCreateRequest,
    ) -> WorkspaceIndexMutationResponse:
        return query_service.intelligence.build(request)

    @app.post(
        f"{API_PREFIX}/workspaces/index/attach",
        response_model=WorkspaceIndexStatusResponse,
    )
    def attach_workspace_index(
        request: WorkspaceIndexAttachRequest,
    ) -> WorkspaceIndexStatusResponse:
        return query_service.intelligence.attach(request)

    @app.get(
        f"{API_PREFIX}/workspaces/{{workspace_id}}/index",
        response_model=WorkspaceIndexStatusResponse,
    )
    def workspace_index_status(
        workspace_id: str,
    ) -> WorkspaceIndexStatusResponse:
        return query_service.intelligence.status(workspace_id)

    @app.post(
        f"{API_PREFIX}/workspaces/{{workspace_id}}/index/update",
        response_model=WorkspaceIndexMutationResponse,
    )
    def update_workspace_index(
        workspace_id: str,
        request: WorkspaceIndexActionRequest,
    ) -> WorkspaceIndexMutationResponse:
        return query_service.intelligence.update(
            workspace_id,
            workspace_trusted=request.workspace_trusted,
        )

    @app.post(
        f"{API_PREFIX}/workspaces/{{workspace_id}}/index/verify",
        response_model=WorkspaceIndexVerificationResponse,
    )
    def verify_workspace_index(
        workspace_id: str,
    ) -> WorkspaceIndexVerificationResponse:
        return query_service.intelligence.verify(workspace_id)

    @app.post(
        f"{API_PREFIX}/workspaces/{{workspace_id}}/index/repair",
        response_model=WorkspaceIndexMutationResponse,
    )
    def repair_workspace_index(
        workspace_id: str,
        request: WorkspaceIndexActionRequest,
    ) -> WorkspaceIndexMutationResponse:
        return query_service.intelligence.repair(
            workspace_id,
            workspace_trusted=request.workspace_trusted,
        )

    @app.post(
        f"{API_PREFIX}/workspaces/{{workspace_id}}/index/cancel",
        response_model=WorkspaceIndexCancellationResponse,
    )
    def cancel_workspace_index(
        workspace_id: str,
    ) -> WorkspaceIndexCancellationResponse:
        return query_service.intelligence.cancel(workspace_id)

    @app.post(
        f"{API_PREFIX}/workspaces/{{workspace_id}}/search",
        response_model=WorkspaceSearchResponse,
    )
    def search_workspace(
        workspace_id: str,
        request: WorkspaceSearchRequest,
    ) -> WorkspaceSearchResponse:
        return query_service.intelligence.search(workspace_id, request)

    @app.get(
        f"{API_PREFIX}/workspaces/{{workspace_id}}/symbols/{{symbol_id}}",
        response_model=WorkspaceSymbolResponse,
    )
    def workspace_symbol(
        workspace_id: str,
        symbol_id: str,
        include_evidence: bool = False,
    ) -> WorkspaceSymbolResponse:
        return query_service.intelligence.symbol(
            workspace_id,
            symbol_id,
            include_evidence=include_evidence,
        )

    @app.get(
        f"{API_PREFIX}/workspaces/{{workspace_id}}/dependencies/{{symbol_id}}",
        response_model=WorkspaceGraphResponse,
    )
    def workspace_dependencies(
        workspace_id: str,
        symbol_id: str,
        depth: int = Query(default=1, ge=0, le=8),
        offset: int = Query(default=0, ge=0, le=100_000),
        limit: int = Query(default=100, ge=1, le=500),
        include_unresolved: bool = False,
        include_evidence: bool = False,
    ) -> WorkspaceGraphResponse:
        return query_service.intelligence.graph(
            workspace_id,
            symbol_id,
            direction="dependencies",
            depth=depth,
            offset=offset,
            limit=limit,
            include_unresolved=include_unresolved,
            include_evidence=include_evidence,
        )

    @app.get(
        f"{API_PREFIX}/workspaces/{{workspace_id}}/dependents/{{symbol_id}}",
        response_model=WorkspaceGraphResponse,
    )
    def workspace_dependents(
        workspace_id: str,
        symbol_id: str,
        depth: int = Query(default=1, ge=0, le=8),
        offset: int = Query(default=0, ge=0, le=100_000),
        limit: int = Query(default=100, ge=1, le=500),
        include_unresolved: bool = False,
        include_evidence: bool = False,
    ) -> WorkspaceGraphResponse:
        return query_service.intelligence.graph(
            workspace_id,
            symbol_id,
            direction="dependents",
            depth=depth,
            offset=offset,
            limit=limit,
            include_unresolved=include_unresolved,
            include_evidence=include_evidence,
        )

    @app.post(
        f"{API_PREFIX}/workspaces/{{workspace_id}}/impact",
        response_model=WorkspaceImpactResponse,
    )
    def workspace_impact(
        workspace_id: str,
        request: WorkspaceImpactRequest,
    ) -> WorkspaceImpactResponse:
        return query_service.intelligence.impact(workspace_id, request)

    @app.post(
        f"{API_PREFIX}/workspaces/{{workspace_id}}/tests",
        response_model=WorkspaceTestsResponse,
    )
    def workspace_tests(
        workspace_id: str,
        request: WorkspaceImpactRequest,
    ) -> WorkspaceTestsResponse:
        return query_service.intelligence.tests(workspace_id, request)

    @app.post(
        f"{API_PREFIX}/workspaces/{{workspace_id}}/context-plan",
        response_model=WorkspaceContextPlanResponse,
    )
    def workspace_context_plan(
        workspace_id: str,
        request: WorkspaceContextPlanRequest,
    ) -> WorkspaceContextPlanResponse:
        return query_service.intelligence.context_plan(workspace_id, request)

    @app.get(f"{API_PREFIX}/providers", response_model=ProviderListResponse)
    def providers() -> ProviderListResponse:
        return query_service.providers()

    @app.post(f"{API_PREFIX}/providers/check", response_model=ProviderSummary)
    def check_provider(request: ProviderCheckRequest) -> ProviderSummary:
        return query_service.check_provider(request.provider, live_consent=request.live_consent)

    @app.get(f"{API_PREFIX}/doctor", response_model=DoctorResponse)
    def doctor(workspace: str | None = None) -> DoctorResponse:
        return query_service.doctor(workspace)

    @app.get(f"{API_PREFIX}/tools", response_model=ToolListResponse)
    def tools() -> ToolListResponse:
        return query_service.tools()

    @app.get(
        f"{API_PREFIX}/tools/{{tool_name}}",
        response_model=ToolDescriptorDetail,
    )
    def tool(tool_name: str) -> ToolDescriptorDetail:
        return query_service.tool(tool_name)

    @app.get(f"{API_PREFIX}/policy", response_model=ToolPolicyResponse)
    def tool_policy() -> ToolPolicyResponse:
        return query_service.tool_policy()

    @app.post(
        f"{API_PREFIX}/policy/evaluate",
        response_model=ToolPolicyEvaluationResponse,
    )
    def evaluate_tool_policy(
        request: ToolPolicyEvaluationRequest,
    ) -> ToolPolicyEvaluationResponse:
        return query_service.evaluate_tool_policy(request)

    @app.get(
        f"{API_PREFIX}/mcp/servers",
        response_model=McpServerListResponse,
    )
    def mcp_servers() -> McpServerListResponse:
        return query_service.mcp_servers()

    @app.post(
        f"{API_PREFIX}/mcp/servers/{{server_id}}/check",
        response_model=McpServerCheckResponse,
    )
    def check_mcp_server(server_id: str) -> McpServerCheckResponse:
        return query_service.check_mcp_server(server_id)

    @app.post(f"{API_PREFIX}/runs", response_model=RunAcceptedResponse, status_code=202)
    def create_run(request: RunCreateRequest, http: Request) -> RunAcceptedResponse:
        return supervisor.submit(request, authorize=lambda: authenticate_local(http))

    @app.post(f"{API_PREFIX}/run-requests/resolve", response_model=RunAcceptedResponse)
    def resolve_run_request(request: RunCreateRequest, http: Request) -> RunAcceptedResponse:
        """Look up the complete original keyed request without admitting work."""
        return supervisor.resolve_submission(request, authorize=lambda: authenticate_local(http))

    @app.get(f"{API_PREFIX}/runs", response_model=RunListResponse)
    def list_runs(
        limit: int = Query(default=100, ge=1, le=1000),
        cursor: str | None = Query(default=None, max_length=2048),
        search: str = Query(default="", max_length=512),
        status: str | None = Query(default=None, max_length=64),
        history: bool = False,
    ):
        return query_service.list_runs(limit, cursor=cursor, search=search,
                                       status=status, history=history)

    @app.get(f"{API_PREFIX}/runs/{{run_id}}", response_model=RunSummary)
    def get_run(run_id: str) -> RunSummary:
        return query_service.run_summary(query_service.get_run(run_id))

    @app.get(
        f"{API_PREFIX}/runs/{{run_id}}/trace",
        response_model=TraceResponse,
    )
    def run_trace(run_id: str) -> TraceResponse:
        return query_service.trace(run_id)

    @app.post(
        f"{API_PREFIX}/runs/{{run_id}}/trace/verify",
        response_model=TraceVerificationResponse,
    )
    def verify_run_trace(run_id: str) -> TraceVerificationResponse:
        return query_service.verify_trace(run_id)

    @app.get(
        f"{API_PREFIX}/runs/{{run_id}}/trace/spans",
        response_model=TraceSpanListResponse,
    )
    def run_trace_spans(
        run_id: str,
        after: int = Query(default=0, ge=0),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> TraceSpanListResponse:
        return query_service.trace_spans(
            run_id,
            after_sequence=after,
            limit=limit,
        )

    @app.get(
        f"{API_PREFIX}/runs/{{run_id}}/trace/spans/{{span_id}}",
        response_model=TraceSpanDetailResponse,
    )
    def run_trace_span(
        run_id: str,
        span_id: str,
    ) -> TraceSpanDetailResponse:
        return query_service.trace_span(run_id, span_id)

    @app.get(
        f"{API_PREFIX}/runs/{{run_id}}/provenance",
        response_model=ProvenanceResponse,
    )
    def run_provenance(run_id: str) -> ProvenanceResponse:
        return query_service.provenance(run_id)

    @app.get(
        f"{API_PREFIX}/runs/{{run_id}}/replayability",
        response_model=RunReplayabilityResponse,
    )
    def run_replayability(
        run_id: str,
        after: int = Query(default=0, ge=0),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> RunReplayabilityResponse:
        return query_service.replayability(
            run_id,
            after_sequence=after,
            limit=limit,
        )

    @app.post(
        f"{API_PREFIX}/runs/{{run_id}}/replays",
        response_model=ReplayAcceptedResponse,
        status_code=202,
    )
    def create_replay(
        run_id: str,
        request: ReplayCreateRequest,
    ) -> ReplayAcceptedResponse:
        return replay_supervisor.submit(run_id, request)

    @app.get(f"{API_PREFIX}/replays", response_model=ReplayListResponse)
    def list_replays(
        source_trace_id: str | None = None,
        status: str | None = Query(
            default=None,
            pattern=(
                "^(pending|running|succeeded|failed|cancelled|"
                "incompatible|awaiting_input)$"
            ),
        ),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> ReplayListResponse:
        return query_service.replays(
            source_trace_id=source_trace_id,
            status=ReplaySessionStatus(status) if status is not None else None,
            limit=limit,
        )

    @app.get(
        f"{API_PREFIX}/replays/{{replay_id}}",
        response_model=ReplaySessionResponse,
    )
    def get_replay(replay_id: str) -> ReplaySessionResponse:
        return query_service.replay(replay_id)

    @app.post(
        f"{API_PREFIX}/replays/{{replay_id}}/cancel",
        response_model=ReplayCancelResponse,
    )
    def cancel_replay(replay_id: str) -> ReplayCancelResponse:
        return replay_supervisor.cancel(replay_id)

    @app.post(
        f"{API_PREFIX}/comparisons",
        response_model=ComparisonResponse,
        status_code=201,
    )
    def create_comparison(
        request: ComparisonCreateRequest,
        after: int = Query(default=0, ge=0),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> ComparisonResponse:
        return query_service.compare(
            request.left,
            request.right,
            after=after,
            limit=limit,
        )

    @app.get(
        f"{API_PREFIX}/comparisons/{{comparison_id}}",
        response_model=ComparisonResponse,
    )
    def get_comparison(
        comparison_id: str,
        after: int = Query(default=0, ge=0),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> ComparisonResponse:
        return query_service.comparison(
            comparison_id,
            after=after,
            limit=limit,
        )

    @app.post(
        f"{API_PREFIX}/traces/import",
        response_model=TraceArchiveImportResponse,
        status_code=201,
    )
    def import_trace(
        request: TraceArchiveImportRequest,
    ) -> TraceArchiveImportResponse:
        return query_service.import_trace_archive(request)

    @app.get(
        f"{API_PREFIX}/traces/{{trace_id}}/export",
        response_model=TraceArchiveExportResponse,
    )
    def export_trace(
        trace_id: str,
        include_source_content: bool = False,
    ) -> TraceArchiveExportResponse:
        return query_service.export_trace_archive(
            trace_id,
            include_source_content=include_source_content,
        )

    @app.post(
        f"{API_PREFIX}/runs/{{run_id}}/fixtures",
        response_model=RegressionFixtureCaptureResponse,
        status_code=201,
    )
    def capture_regression_fixture(
        run_id: str,
        request: RegressionFixtureCaptureRequest,
    ) -> RegressionFixtureCaptureResponse:
        return query_service.capture_regression_fixture(run_id, request)

    @app.post(f"{API_PREFIX}/runs/{{run_id}}/resume", response_model=ResumeResponse)
    def resume_run(run_id: str, http: Request) -> ResumeResponse:
        if query_service.get_run(run_id).workflow_type == "customer_repair":
            raise RepairError("Use Customer repair to reconcile this plan. Coding resume cannot dispatch customer corrections.", status=409)
        return supervisor.resume(run_id, authorize=lambda: authenticate_local(http))

    @app.post(f"{API_PREFIX}/runs/{{run_id}}/cancel", response_model=CancelResponse)
    def cancel_run(
        run_id: str,
        request: RunActionRequest | None = None,
    ) -> CancelResponse:
        if query_service.get_run(run_id).workflow_type == "customer_repair":
            connected_repair_service().stop(run_id)
            return CancelResponse(run_id=run_id, status=query_service.get_run(run_id).status.value, cancellation_requested=True,
                cancellation=CancellationLifecycle(requested=True, acknowledged=True, scheduling_stopped=True,
                    acknowledgement_source="application-target-plan-revocation", resume_eligible=False))
        return supervisor.cancel(run_id, request.reason if request else None)

    @app.get(f"{API_PREFIX}/runs/{{run_id}}/tasks", response_model=TaskListResponse)
    def tasks(run_id: str) -> TaskListResponse:
        return query_service.tasks(run_id)

    @app.get(
        f"{API_PREFIX}/runs/{{run_id}}/attempts",
        response_model=AttemptListResponse,
    )
    def attempts(
        run_id: str,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> AttemptListResponse:
        return query_service.attempts(run_id, limit=limit)

    @app.get(
        f"{API_PREFIX}/runs/{{run_id}}/scheduler",
        response_model=SchedulerResponse,
    )
    def scheduler(run_id: str) -> SchedulerResponse:
        return query_service.scheduler(run_id)

    @app.get(
        f"{API_PREFIX}/runs/{{run_id}}/worktrees",
        response_model=WorktreeListResponse,
    )
    def worktrees(run_id: str) -> WorktreeListResponse:
        return query_service.worktrees(run_id)

    @app.get(f"{API_PREFIX}/runs/{{run_id}}/usage", response_model=UsageResponse)
    def usage(run_id: str) -> UsageResponse:
        return query_service.usage(run_id)

    @app.get(
        f"{API_PREFIX}/runs/{{run_id}}/tool-invocations",
        response_model=ToolInvocationListResponse,
    )
    def tool_invocations(
        run_id: str,
        after: int = Query(default=0, ge=0),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> ToolInvocationListResponse:
        return query_service.tool_invocations(
            run_id,
            after_sequence=after,
            limit=limit,
        )

    @app.get(
        f"{API_PREFIX}/runs/{{run_id}}/tool-invocations/{{invocation_id}}",
        response_model=ToolInvocationDetail,
    )
    def tool_invocation(
        run_id: str,
        invocation_id: str,
    ) -> ToolInvocationDetail:
        return query_service.tool_invocation(run_id, invocation_id)

    @app.post(
        f"{API_PREFIX}/runs/{{run_id}}/tool-invocations/{{invocation_id}}/cancel",
        response_model=ToolInvocationCancelResponse,
    )
    def cancel_tool_invocation(
        run_id: str,
        invocation_id: str,
        request: ToolInvocationCancelRequest | None = None,
    ) -> ToolInvocationCancelResponse:
        invocation = query_service.cancellable_tool_invocation(
            run_id,
            invocation_id,
        )
        reason = request.reason if request else None
        cancellation_reason = reason or f"Cancel tool invocation {invocation_id}."
        DurableExecutionEngine(query_service.store).request_cancellation(
            run_id,
            cancellation_reason,
        )
        cancelled = supervisor.cancel(
            run_id,
            cancellation_reason,
        )
        return ToolInvocationCancelResponse(
            run_id=run_id,
            invocation_id=invocation_id,
            invocation_status=invocation.status.value,
            run_cancellation_requested=cancelled.cancellation_requested,
            cancellation=cancelled.cancellation,
        )

    @app.get(
        f"{API_PREFIX}/runs/{{run_id}}/tool-audit",
        response_model=ToolAuditListResponse,
    )
    def tool_audit(
        run_id: str,
        after: int = Query(default=0, ge=0),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> ToolAuditListResponse:
        return query_service.tool_audit(
            run_id,
            after_sequence=after,
            limit=limit,
        )

    @app.get(
        f"{API_PREFIX}/runs/{{run_id}}/report",
        response_model=RunReportResponse,
    )
    def report(run_id: str) -> RunReportResponse:
        return query_service.report(run_id)

    def event_response(request: Request, run_id: str | None = None):
        header_cursor = request.headers.get("last-event-id")
        query_cursor = request.query_params.get("after")
        cursor = parse_event_cursor(query_cursor or header_cursor)
        return StreamingResponse(
            stream_events(
                event_reader,
                after_sequence=cursor,
                run_id=run_id,
                disconnected=request.is_disconnected,
                single_page=request.query_params.get("page") == "1",
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-store",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                **({"X-Syndra-Page": "1"} if request.query_params.get("page") == "1" else {}),
            },
        )

    @app.get(f"{API_PREFIX}/events")
    async def events(request: Request):
        return event_response(request)

    @app.get(f"{API_PREFIX}/runs/{{run_id}}/events")
    def run_events(run_id: str, request: Request):
        query_service.get_run(run_id)
        return event_response(request, run_id)

    @app.get(
        f"{API_PREFIX}/runs/{{run_id}}/approvals",
        response_model=ApprovalListResponse,
    )
    def approvals(run_id: str) -> ApprovalListResponse:
        return query_service.approvals(run_id)

    @app.post(
        f"{API_PREFIX}/runs/{{run_id}}/approvals/{{approval_id}}/approve",
        response_model=ApprovalDecisionResponse,
    )
    def approve(
        run_id: str,
        approval_id: str,
        request: ApprovalDecisionRequest,
    ) -> ApprovalDecisionResponse:
        return query_service.decide_approval(
            run_id,
            approval_id,
            request,
            ApprovalOutcome.APPROVED,
        )

    @app.post(
        f"{API_PREFIX}/runs/{{run_id}}/approvals/{{approval_id}}/reject",
        response_model=ApprovalDecisionResponse,
    )
    def reject(
        run_id: str,
        approval_id: str,
        request: ApprovalDecisionRequest,
    ) -> ApprovalDecisionResponse:
        return query_service.decide_approval(
            run_id,
            approval_id,
            request,
            ApprovalOutcome.REJECTED,
        )

    @app.get(
        f"{API_PREFIX}/runs/{{run_id}}/changes",
        response_model=ChangeListResponse,
    )
    def changes(run_id: str) -> ChangeListResponse:
        return query_service.repository.list_changes(query_service.get_run(run_id))

    @app.get(f"{API_PREFIX}/runs/{{run_id}}/diff", response_model=DiffResponse)
    def diff(
        run_id: str,
        path: str | None = None,
        byte_limit: int = Query(default=30_000, ge=1, le=MAX_REQUEST_BYTES),
    ) -> DiffResponse:
        return query_service.repository.diff(
            query_service.get_run(run_id),
            path=path,
            byte_limit=byte_limit,
        )

    @app.get(
        f"{API_PREFIX}/runs/{{run_id}}/changes/{{path:path}}",
        response_model=FileContentResponse,
    )
    def file_content(
        run_id: str,
        path: str,
        revision: str = Query(default="after", pattern="^(before|after)$"),
    ) -> FileContentResponse:
        return query_service.repository.file_content(
            query_service.get_run(run_id),
            path,
            revision=revision,
        )

    app.add_middleware(ControlAdmissionMiddleware, admission=ControlAdmission())
    return app


async def _buffer_bounded_request_body(request: Request) -> bool:
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_REQUEST_BYTES:
            return False
        if chunk:
            chunks.append(chunk)
    request._body = b"".join(chunks)
    return True


def default_app(
    *,
    token: str,
    config: AgentBusConfig,
    supervisor: BackgroundRunSupervisor,
    daemon_id: str,
    host: str,
    port: int,
):
    query = ControlQueryService(config)
    return create_app(
        token=token,
        query_service=query,
        supervisor=supervisor,
        context=ControlAppContext(
            daemon_id=daemon_id,
            host=host,
            port=port,
            started_at=datetime.now(timezone.utc),
            state_database=str(config.state_database_path.resolve()),
        ),
    )


def _error_json(
    response_type,
    *,
    code: str,
    message: str,
    status_code: int,
    retryable: bool = False,
    details: dict[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
):
    payload = ErrorResponse(
        error=ErrorBody(
            code=code,
            message=message,
            retryable=retryable,
            details=details or {},
        )
    )
    return response_type(
        status_code=status_code,
        content=payload.model_dump(mode="json"),
        headers=headers,
    )


def _reject_nonfinite_json() -> None:
    raise ValueError("Non-finite JSON values are not supported.")


def _safe_http_error(status_code: int) -> tuple[str, str]:
    errors = {
        400: ("invalid_request", "The request body could not be parsed."),
        404: ("not_found", "The requested control-plane resource was not found."),
        405: ("method_not_allowed", "The request method is not supported."),
        413: ("request_too_large", "The request exceeds the control-plane limit."),
        415: ("invalid_content_type", "The request content type is not supported."),
    }
    return errors.get(
        status_code,
        ("http_error", "The control-plane request was rejected."),
    )


def _bounded_validation_issues(
    errors: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for error in errors[:MAX_VALIDATION_ISSUES]:
        issue_type = _bounded_validation_text(
            error.get("type"),
            default="validation_error",
        )
        location = list(error.get("loc", ()))[:MAX_VALIDATION_LOCATION_PARTS]
        if issue_type == "extra_forbidden" and location:
            location[-1] = "[unexpected field]"
        issues.append(
            {
                "location": [
                    _bounded_validation_text(part, default="[invalid]")
                    for part in location
                ],
                "message": _bounded_validation_text(
                    error.get("msg"),
                    default="Invalid value.",
                ),
                "type": issue_type,
            }
        )
    return issues


def _bounded_validation_text(value: Any, *, default: str) -> str:
    if value is None:
        return default
    safe = redact_text(str(value), max_chars=MAX_VALIDATION_TEXT_CHARS)
    return safe or default
