"""Synchronous local control client. UI code calls these methods from workers."""

from __future__ import annotations

import subprocess
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar
from uuid import uuid4

from pydantic import ValidationError

from agentbus import __version__
from agentbus.config import AgentBusConfig
from agentbus.control import models as m
from agentbus.control.registry import DaemonRegistry, process_matches
from agentbus.control.version import API_PREFIX, CONTROL_PROTOCOL_VERSION

from .continuity import Handoff
from .events import Cursor, RunSnapshot
from .handshake import check_owner, launch
from .transport import ShellConnectionError, Transport, segment

_Response = TypeVar("_Response", bound=m.ProtocolModel)


class LocalClient:
    def __init__(
        self,
        workspace: Path,
        entry: m.DaemonRegistryEntry,
        transport: Transport,
        process: subprocess.Popen[bytes] | None,
        cursor_dir: Path,
    ):
        self._workspace = workspace
        self._entry = entry
        self._transport = transport
        self._process = process
        self._cursor_dir = cursor_dir
        self.handoff: Handoff | None = None
        self._approval_lock = threading.Lock()
        self._event_lock = threading.Lock()
        self._closed = False
        self.stale = True

    @classmethod
    def start(
        cls,
        config: AgentBusConfig,
        *,
        registry_path: str | Path | None = None,
        cursor_dir: Path | None = None,
        startup_timeout: float = 20,
        share: bool = False,
    ) -> LocalClient:
        """Use the already resolved configuration without reading the workspace again."""
        entry, transport, process = launch(config, registry_path, startup_timeout)
        client = cls(
            config.workspace_path,
            entry,
            transport,
            process,
            cursor_dir or Path.home() / ".syndra" / "shell" / "cursors",
        )
        try:
            client.reconnect()
            if share:
                client.handoff = Handoff(
                    config.workspace_path, config.state_database_path
                )
                client.handoff.grant(entry, transport._token.get_secret_value())
        except BaseException:
            client.close()
            raise
        return client

    @classmethod
    def attach(
        cls, config: AgentBusConfig, *, registry_path: str | Path | None = None
    ) -> LocalClient:
        registry = DaemonRegistry(registry_path)
        database = config.state_database_path
        candidates = [
            e
            for e in registry.list()
            if e.state_database == str(database) and process_matches(e)
        ]
        if len(candidates) != 1:
            raise ShellConnectionError(
                "No unique active daemon. Check daemon status. If retired, use trust then resolve."
            )
        entry = candidates[0]
        if (
            entry.registry_path != str(registry.path)
            or entry.host != "127.0.0.1"
            or not entry.port
            or entry.protocol_version != CONTROL_PROTOCOL_VERSION
            or entry.agentbus_version != __version__
        ):
            raise ShellConnectionError("Incompatible daemon identity.")
        handoff = Handoff(config.workspace_path, database)
        transport = Transport(entry.host, entry.port, handoff.credential(entry))
        client = cls(
            config.workspace_path,
            entry,
            transport,
            None,
            Path.home() / ".syndra" / "shell" / "cursors" / uuid4().hex,
        )
        client.handoff = handoff
        try:
            client.reconnect()
        except BaseException:
            client.close()
            raise
        return client

    def revoke_handoff(self) -> None:
        if self._process is None or self.handoff is None:
            raise ShellConnectionError(
                "Only the owning terminal can retire its handoff."
            )
        self.handoff.revoke(self._entry)

    def detach(self) -> None:
        self.stale = True

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self.detach()
            self._transport.close()
            # This is *not* a cancellation signal. The daemon exits once idle.
            if self._process is None:
                return
            if self._process.stdin is not None:
                self._process.stdin.close()
            threading.Thread(target=self._process.wait, daemon=True).start()

    def shutdown(self) -> None:
        if self._process is None:
            raise ShellConnectionError(
                "Only the owning terminal can shut down this daemon."
            )
        if self.handoff:
            self.revoke_handoff()
        self.close()
        try:
            self._process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            raise ShellConnectionError(
                "Daemon still running. It will exit after active work finishes."
            ) from None

    def _request(
        self,
        path: str,
        model: type[_Response],
        *,
        post: bool = False,
        body: m.ProtocolModel | None = None,
        query: dict[str, Any] | None = None,
        reconnecting: bool = False,
    ) -> _Response:
        if self._closed or (self.stale and not reconnecting):
            raise ShellConnectionError("Detached or stale session. Reconnect first.")
        try:
            if self._process is not None:
                check_owner(self._entry, self._process)
            elif (
                not process_matches(self._entry)
                or not self.handoff
                or self.handoff.credential(self._entry)
                != self._transport._token.get_secret_value()
            ):
                raise ShellConnectionError(
                    "Private handoff expired. Reconcile before retrying."
                )
            result = self._transport.json(
                "POST" if post or body is not None else "GET",
                API_PREFIX + path,
                body=body.model_dump(mode="json") if body is not None else None,
                query=query,
            )
            return model.model_validate(result)
        except ValidationError:
            self.detach()
            raise ShellConnectionError(
                "Daemon response failed protocol validation."
            ) from None
        except ShellConnectionError as error:
            if (
                error.status is None
                or error.status in (401, 403)
                or error.status >= 500
            ):
                self.detach()
            raise

    def reconnect(self) -> m.InfoResponse:
        details = self._request("/info", m.InfoResponse, reconnecting=True)
        for name in (
            "daemon_id",
            "host",
            "port",
            "pid",
            "started_at",
            "state_database",
            "agentbus_version",
            "protocol_version",
        ):
            if getattr(details, name) != getattr(self._entry, name):
                self.detach()
                raise ShellConnectionError(
                    "Daemon identity changed. Start a new session."
                )
        self.stale = False
        return details

    def info(self) -> m.InfoResponse:
        return self.reconnect()

    def _check_workspace(self, workspace: str) -> None:
        if Path(workspace).resolve() != self._workspace:
            raise ShellConnectionError(
                "Workspace mismatch. Open the correct session first."
            )

    def validate_workspace(self, workspace: str) -> m.WorkspaceValidationResponse:
        self._check_workspace(workspace)
        return self._request(
            "/workspaces/validate",
            m.WorkspaceValidationResponse,
            body=m.WorkspaceValidationRequest(workspace=workspace),
        )

    def studio(self, run_id: str | None = None) -> str:
        import re

        if run_id:
            self.run(run_id)
        launch = self._request(
            "/studio/launch",
            m.StudioLaunchResponse,
            body=m.StudioLaunchRequest(run_id=run_id),
        )
        if not re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}/", launch.launch_url):
            raise ShellConnectionError("Unexpected Studio origin.")
        return launch.launch_url

    def providers(self) -> m.ProviderListResponse:
        return self._request("/providers", m.ProviderListResponse)

    def check_provider(self, request: m.ProviderCheckRequest) -> m.ProviderSummary:
        return self._request("/providers/check", m.ProviderSummary, body=request)

    def doctor(self, workspace: str) -> m.DoctorResponse:
        self._check_workspace(workspace)
        return self._request(
            "/doctor", m.DoctorResponse, query={"workspace": workspace}
        )

    def tools(self) -> m.ToolListResponse:
        return self._request("/tools", m.ToolListResponse)

    def policy(self) -> m.ToolPolicyResponse:
        return self._request("/policy", m.ToolPolicyResponse)

    def mcp_servers(self) -> m.McpServerListResponse:
        return self._request("/mcp/servers", m.McpServerListResponse)

    def runs(
        self, workspace: str | None = None, cursor: str | None = None, search: str = ""
    ) -> m.RunListResponse:
        if workspace is not None:
            self._check_workspace(workspace)
        response = self._request(
            "/runs",
            m.RunListResponse,
            query={
                "history": "true",
                "limit": 25,
                "cursor": cursor,
                "search": search,
            },
        )
        runs = [run for run in response.runs if Path(run.workspace) == self._workspace]
        return m.RunListResponse(
            runs=runs, total=len(runs), next_cursor=response.next_cursor
        )

    def _intent(self, path: str, request: m.RunCreateRequest) -> m.RunAcceptedResponse:
        self._check_workspace(request.workspace)
        if not request.submission_key:
            raise ShellConnectionError("A submission identity is required.")
        result = self._request(path, m.RunAcceptedResponse, body=request)
        self._check_workspace(result.workspace)
        return result

    def submit(self, request: m.RunCreateRequest) -> m.RunAcceptedResponse:
        return self._intent("/runs", request)

    def resolve(self, request: m.RunCreateRequest) -> m.RunAcceptedResponse:
        return self._intent("/run-requests/resolve", request)

    def run(self, run_id: str) -> m.RunSummary:
        run = self._request(f"/runs/{segment(run_id)}", m.RunSummary)
        if run.run_id != run_id:
            self.detach()
            raise ShellConnectionError("Mismatched run identity. Reconnect first.")
        self._check_workspace(run.workspace)
        return run

    def _path(self, run_id: str) -> str:
        return "/runs/" + self.run(run_id).run_id

    def snapshot(self, run_id: str) -> RunSnapshot:
        with self._event_lock, self._transport.display_page():
            path = self._path(run_id)
            cursor = Cursor(self._cursor_dir, self._entry.state_database, run_id)
            try:
                events, sequence, gap = cursor.page(
                    self._transport,
                    API_PREFIX + path + "/events",
                    run_id,
                )
                # The first run read already validated the selected workspace
                # and identity. Keep the final authoritative run read and fetch
                # live approvals. Decisions still revalidate independently.
                approvals = self._read_approvals(path, run_id).approvals
                run = self.run(run_id)
                if events:
                    cursor.save(events[-1])
                return RunSnapshot(run, events, sequence, gap, tuple(approvals))
            except OSError:
                raise ShellConnectionError(
                    "Event cursor unavailable. Check storage."
                ) from None
            except ShellConnectionError:
                self.detach()
                raise

    def approvals(self, run_id: str) -> m.ApprovalListResponse:
        return self._read_approvals(self._path(run_id), run_id)

    def _read_approvals(self, path: str, run_id: str) -> m.ApprovalListResponse:
        result = self._request(path + "/approvals", m.ApprovalListResponse)
        if result.run_id != run_id or any(a.run_id != run_id for a in result.approvals):
            self.detach()
            raise ShellConnectionError("Approval identity mismatch. Reconnect first.")
        return result

    def decide(
        self, approval: m.ApprovalSummary, *, approve: bool, reason: str
    ) -> m.ApprovalDecisionResponse:
        if not reason.strip():
            raise ShellConnectionError("Record a decision reason first.")
        with self._approval_lock:
            current = [
                a
                for a in self.approvals(approval.run_id).approvals
                if a.approval_id == approval.approval_id
            ]
            if (
                current != [approval]
                or approval.state != "pending"
                or (
                    approval.expires_at is not None
                    and (
                        approval.expires_at.tzinfo is None
                        or approval.expires_at <= datetime.now(UTC)
                    )
                )
            ):
                raise ShellConnectionError(
                    "Approval changed or expired. Review current details."
                )
            decision = "approve" if approve else "reject"
            return self._request(
                f"/runs/{segment(approval.run_id)}/approvals/{segment(approval.approval_id)}/{decision}",
                m.ApprovalDecisionResponse,
                body=m.ApprovalDecisionRequest(
                    revision=approval.revision, reason=reason
                ),
            )

    def cancel(self, run_id: str, reason: str = "") -> m.CancelResponse:
        return self._request(
            self._path(run_id) + "/cancel",
            m.CancelResponse,
            body=m.RunActionRequest(reason=reason or None),
        )

    def resume(self, run_id: str) -> m.ResumeResponse:
        return self._request(
            self._path(run_id) + "/resume", m.ResumeResponse, post=True
        )

    def tasks(self, run_id: str) -> m.TaskListResponse:
        return self._request(self._path(run_id) + "/tasks", m.TaskListResponse)

    def usage(self, run_id: str) -> m.UsageResponse:
        return self._request(self._path(run_id) + "/usage", m.UsageResponse)

    def report(self, run_id: str) -> m.RunReportResponse:
        return self._request(self._path(run_id) + "/report", m.RunReportResponse)

    def worktrees(self, run_id: str) -> m.WorktreeListResponse:
        return self._request(self._path(run_id) + "/worktrees", m.WorktreeListResponse)

    def scheduler(self, run_id: str) -> m.SchedulerResponse:
        return self._request(self._path(run_id) + "/scheduler", m.SchedulerResponse)

    def invocations(self, run_id: str, after: int = 0) -> m.ToolInvocationListResponse:
        return self._request(
            self._path(run_id) + "/tool-invocations",
            m.ToolInvocationListResponse,
            query={"after": after},
        )

    def invocation(self, run_id: str, invocation_id: str) -> m.ToolInvocationDetail:
        return self._request(
            self._path(run_id) + "/tool-invocations/" + segment(invocation_id),
            m.ToolInvocationDetail,
        )

    def audit(self, run_id: str, after: int = 0) -> m.ToolAuditListResponse:
        return self._request(
            self._path(run_id) + "/tool-audit",
            m.ToolAuditListResponse,
            query={"after": after},
        )

    def changes(self, run_id: str) -> m.ChangeListResponse:
        return self._request(self._path(run_id) + "/changes", m.ChangeListResponse)

    def diff(self, run_id: str, path: str | None = None) -> m.DiffResponse:
        return self._request(
            self._path(run_id) + "/diff", m.DiffResponse, query={"path": path}
        )

    def trace(self, run_id: str) -> m.TraceResponse:
        return self._request(self._path(run_id) + "/trace", m.TraceResponse)

    def verify_trace(self, run_id: str) -> m.TraceVerificationResponse:
        return self._request(
            self._path(run_id) + "/trace/verify", m.TraceVerificationResponse, post=True
        )

    def provenance(self, run_id: str) -> m.ProvenanceResponse:
        return self._request(self._path(run_id) + "/provenance", m.ProvenanceResponse)

    def replayability(self, run_id: str, after: int = 0) -> m.RunReplayabilityResponse:
        return self._request(
            self._path(run_id) + "/replayability",
            m.RunReplayabilityResponse,
            query={"after": after},
        )

    def replay(
        self, run_id: str, request: m.ReplayCreateRequest
    ) -> m.ReplayAcceptedResponse:
        return self._request(
            self._path(run_id) + "/replays", m.ReplayAcceptedResponse, body=request
        )

    def comparison(self, request: m.ComparisonCreateRequest) -> m.ComparisonResponse:
        return self._request("/comparisons", m.ComparisonResponse, body=request)

    def export_trace(self, run_id: str) -> m.TraceArchiveExportResponse:
        trace_id = segment(self.trace(run_id).trace_id)
        return self._request(f"/traces/{trace_id}/export", m.TraceArchiveExportResponse)

    def import_trace(
        self, request: m.TraceArchiveImportRequest
    ) -> m.TraceArchiveImportResponse:
        return self._request(
            "/traces/import", m.TraceArchiveImportResponse, body=request
        )

    def index_build(
        self, workspace: str, *, trusted: bool = False
    ) -> m.WorkspaceIndexMutationResponse:
        self._check_workspace(workspace)
        return self._request(
            "/workspaces/index",
            m.WorkspaceIndexMutationResponse,
            body=m.WorkspaceIndexCreateRequest(
                workspace=workspace, workspace_trusted=trusted
            ),
        )

    def index_attach(self, workspace: str) -> m.WorkspaceIndexStatusResponse:
        self._check_workspace(workspace)
        return self._request(
            "/workspaces/index/attach",
            m.WorkspaceIndexStatusResponse,
            body=m.WorkspaceIndexAttachRequest(workspace=workspace),
        )

    def index_status(self, workspace_id: str) -> m.WorkspaceIndexStatusResponse:
        return self._request(
            f"/workspaces/{segment(workspace_id)}/index", m.WorkspaceIndexStatusResponse
        )

    def index_update(
        self, workspace_id: str, *, trusted: bool = False
    ) -> m.WorkspaceIndexMutationResponse:
        return self._request(
            f"/workspaces/{segment(workspace_id)}/index/update",
            m.WorkspaceIndexMutationResponse,
            body=m.WorkspaceIndexActionRequest(workspace_trusted=trusted),
        )

    def index_repair(
        self, workspace_id: str, *, trusted: bool = False
    ) -> m.WorkspaceIndexMutationResponse:
        return self._request(
            f"/workspaces/{segment(workspace_id)}/index/repair",
            m.WorkspaceIndexMutationResponse,
            body=m.WorkspaceIndexActionRequest(workspace_trusted=trusted),
        )

    def index_verify(self, workspace_id: str) -> m.WorkspaceIndexVerificationResponse:
        return self._request(
            f"/workspaces/{segment(workspace_id)}/index/verify",
            m.WorkspaceIndexVerificationResponse,
            post=True,
        )

    def index_cancel(self, workspace_id: str) -> m.WorkspaceIndexCancellationResponse:
        return self._request(
            f"/workspaces/{segment(workspace_id)}/index/cancel",
            m.WorkspaceIndexCancellationResponse,
            post=True,
        )

    def search(
        self, workspace_id: str, query: str, offset: int = 0
    ) -> m.WorkspaceSearchResponse:
        return self._request(
            f"/workspaces/{segment(workspace_id)}/search",
            m.WorkspaceSearchResponse,
            body=m.WorkspaceSearchRequest(query=query, offset=offset),
        )

    def symbol(self, workspace_id: str, symbol_id: str) -> m.WorkspaceSymbolResponse:
        return self._request(
            f"/workspaces/{segment(workspace_id)}/symbols/{segment(symbol_id)}",
            m.WorkspaceSymbolResponse,
        )

    def dependencies(
        self, workspace_id: str, symbol_id: str
    ) -> m.WorkspaceGraphResponse:
        return self._request(
            f"/workspaces/{segment(workspace_id)}/dependencies/{segment(symbol_id)}",
            m.WorkspaceGraphResponse,
        )

    def dependents(self, workspace_id: str, symbol_id: str) -> m.WorkspaceGraphResponse:
        return self._request(
            f"/workspaces/{segment(workspace_id)}/dependents/{segment(symbol_id)}",
            m.WorkspaceGraphResponse,
        )

    def impact(self, workspace_id: str, subject: str) -> m.WorkspaceImpactResponse:
        return self._request(
            f"/workspaces/{segment(workspace_id)}/impact",
            m.WorkspaceImpactResponse,
            body=m.WorkspaceImpactRequest(subjects=[subject]),
        )

    def tests_for(self, workspace_id: str, subject: str) -> m.WorkspaceTestsResponse:
        return self._request(
            f"/workspaces/{segment(workspace_id)}/tests",
            m.WorkspaceTestsResponse,
            body=m.WorkspaceImpactRequest(subjects=[subject]),
        )

    def context_plan(
        self, workspace_id: str, task: str
    ) -> m.WorkspaceContextPlanResponse:
        return self._request(
            f"/workspaces/{segment(workspace_id)}/context-plan",
            m.WorkspaceContextPlanResponse,
            body=m.WorkspaceContextPlanRequest(task=task),
        )
