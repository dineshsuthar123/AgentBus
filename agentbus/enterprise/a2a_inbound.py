"""A2A 1.0 JSON-RPC admission for the tenant-scoped native digest worker."""

from __future__ import annotations

import base64
import binascii
import re
from datetime import datetime, timezone
from hashlib import sha256
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import uuid4

import anyio
import psycopg
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout, TooManyRequests
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from starlette.requests import ClientDisconnect

from .actions import agent_row
from .audit import append_event
from .auth import Principal, require_principal, validate_current
from .gateway.wire import header_value, json_bytes, parse_json
from .models import ActionInput
from .policy import load_policy
from .runtime.models import DigestPayload, JobSubmission
from .runtime.store import RuntimeErrorResponse, RuntimeStore
from .scopes import check_agent_scope
from .sdk import _validate_endpoint


WIRE_VERSION = "1.0"
OPERATION = "a2a.runtime.digest.verify"
RESOURCE = "a2a:runtime:digest.verify.v1"
RPC_PATH = "/v1/a2a"
MAX_BODY = 96 * 1024
_WAIT_SECONDS = 5
_JOB_ID = re.compile(r"^[0-9a-f]{32}$")
_ID = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^[^\x00-\x1f\x7f]+$")]
_NATIVE_STATUS = {
    "queued": "TASK_STATE_SUBMITTED",
    "running": "TASK_STATE_WORKING",
    "succeeded": "TASK_STATE_COMPLETED",
    "failed": "TASK_STATE_FAILED",
    "cancelled": "TASK_STATE_CANCELED",
    "uncertain": "TASK_STATE_UNSPECIFIED",
}
_TERMINAL = frozenset(value for key, value in _NATIVE_STATUS.items() if key not in ("queued", "running"))
_TASK_ROWS = """
    SELECT j.id, j.status, j.updated_at, j.result, j.error_code, t.context_id
    FROM a2a_runtime_tasks t
    JOIN runtime_jobs j ON (j.tenant_id,j.id,j.requester_id) = (t.tenant_id,t.job_id,t.principal_id)
    WHERE t.tenant_id = %s AND t.principal_id = %s
"""


class _ProtocolError(Exception):
    def __init__(
        self, code: int, message: str, *, status: int = 200, reason: str | None = None, task_id: str | None = None
    ):
        super().__init__(message)
        self.code = code
        self.status = status
        self.reason = reason
        self.task_id = task_id


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Part(_Input):
    data: DigestPayload
    mediaType: Literal["application/json"] | None = None


class _Message(_Input):
    messageId: _ID
    role: Literal["ROLE_USER"]
    parts: list[_Part] = Field(min_length=1, max_length=1)
    contextId: _ID | None = None
    taskId: _ID | None = None
    metadata: dict[str, Any] | None = None


class _SendConfig(_Input):
    returnImmediately: bool = False
    acceptedOutputModes: list[str] = Field(default_factory=list, max_length=16)
    historyLength: int = Field(default=0, ge=0, le=100)
    taskPushNotificationConfig: dict[str, Any] | None = None


class _Send(_Input):
    message: _Message
    configuration: _SendConfig = Field(default_factory=_SendConfig)
    metadata: dict[str, Any] | None = None
    tenant: _ID | None = None


class _TaskLookup(_Input):
    id: _ID
    tenant: _ID | None = None


class _Get(_TaskLookup):
    historyLength: int = Field(default=0, ge=0, le=100)


class _Cancel(_TaskLookup):
    metadata: dict[str, Any] | None = None


class _List(_Input):
    tenant: _ID | None = None
    contextId: _ID | None = None
    status: Literal[
        "TASK_STATE_UNSPECIFIED", "TASK_STATE_SUBMITTED", "TASK_STATE_WORKING",
        "TASK_STATE_COMPLETED", "TASK_STATE_FAILED", "TASK_STATE_CANCELED",
        "TASK_STATE_INPUT_REQUIRED", "TASK_STATE_REJECTED", "TASK_STATE_AUTH_REQUIRED",
    ] | None = None
    pageSize: int = Field(default=50, ge=1, le=100)
    pageToken: str = Field(default="", max_length=320)
    historyLength: int = Field(default=0, ge=0, le=100)
    statusTimestampAfter: str | None = Field(default=None, max_length=40)
    includeArtifacts: bool = False


def _timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
        raise ValueError("Timestamp must be UTC")
    return parsed


def _task(row: dict, context_id: str, *, include_artifacts: bool = True) -> dict:
    status = {"state": _NATIVE_STATUS[row["status"]], "timestamp": _timestamp(row["updated_at"])}
    result: dict = {"id": row["id"], "contextId": context_id, "status": status}
    if row["error_code"]:
        result["metadata"] = {"runtimeError": row["error_code"], "nativeStatus": row["status"]}
    if include_artifacts:
        artifacts: list[dict] = []
        if row["result"] is not None:
            artifacts.append({
                "artifactId": f"{row['id']}-digest",
                "name": "Digest verification",
                "parts": [{"data": row["result"], "mediaType": "application/json"}],
            })
        result["artifacts"] = artifacts
    return result


def _error(request_id: str | int | None, problem: _ProtocolError) -> JSONResponse:
    body: dict[str, Any] = {"code": problem.code, "message": str(problem)}
    if problem.reason:
        detail: dict[str, Any] = {
            "@type": "type.googleapis.com/google.rpc.ErrorInfo",
            "domain": "syndra",
            "reason": problem.reason,
        }
        if problem.task_id:
            detail["metadata"] = {"taskId": problem.task_id}
        body["data"] = [detail]
    headers = {"cache-control": "no-store"}
    if problem.status == 401:
        headers["www-authenticate"] = "Bearer"
    elif problem.status == 429:
        headers["retry-after"] = "1"
    return JSONResponse(
        {"jsonrpc": "2.0", "id": request_id, "error": body},
        status_code=problem.status, headers=headers,
    )


def _task_missing() -> _ProtocolError:
    return _ProtocolError(-32001, "Task not found")


def _unsupported() -> _ProtocolError:
    return _ProtocolError(-32004, "Operation unsupported by the digest agent")


def _require_organization(supplied: str | None, actor: Principal) -> None:
    if supplied is not None and supplied != actor.tenant_id:
        raise _task_missing()


def _runtime_error(error: RuntimeErrorResponse) -> _ProtocolError:
    if error.status == 404:
        return _task_missing()
    if error.code == "JOB_ALREADY_TERMINAL":
        return _ProtocolError(-32002, "Task cannot be canceled")
    if error.code == "JOB_IDEMPOTENCY_CONFLICT":
        return _ProtocolError(-32602, "Message ID is already bound to different data", reason=error.code)
    if error.status == 429:
        return _ProtocolError(-32603, "Digest job queue is full", status=429, reason=error.code)
    return _ProtocolError(-32603, "Digest workflow unavailable", status=503, reason=error.code)


class _NativeTasks:
    def __init__(self, request: Request, actor: Principal):
        self.db = request.app.state.db
        self.runtime = RuntimeStore(self.db)
        self.policy = request.app.state.actions.policy
        self.actor = actor

    def _subject(self, conn):
        validate_current(conn, self.actor)
        agent = agent_row(conn, self.actor.agent_id)
        check_agent_scope(conn, self.actor, agent)
        if not agent["enabled"] or OPERATION not in agent["capabilities"]:
            raise _ProtocolError(-32004, "Agent lacks the registered A2A capability", status=403)
        return agent

    def submit(self, params: _Send) -> dict:
        message = params.message
        if message.taskId is not None or message.contextId is not None:
            raise _unsupported()
        part = message.parts[0].data
        message_key = sha256(message.messageId.encode("utf-8")).hexdigest()
        key = f"a2a:{message_key}"
        job = JobSubmission(kind="digest.verify.v1", payload=part, idempotency_key=key)
        policy_input = ActionInput(
            agent_id=self.actor.agent_id, operation=OPERATION, resource=RESOURCE,
            arguments={"expected_sha256": part.expected_sha256},
            idempotency_key=message_key,
        )
        context_id = None

        def admit(conn, row: dict, *, created: bool) -> None:
            nonlocal context_id
            agent = self._subject(conn)
            version, rules = load_policy(conn)
            decision = self.policy.evaluate(version, rules, agent, policy_input)
            if decision.effect not in ("ALLOW", "REQUIRE_ADDITIONAL_VERIFICATION"):
                raise _ProtocolError(-32004, "Current policy does not authorize this digest task", status=403)
            if created:
                context_id = uuid4().hex
                conn.execute(
                    """
                    INSERT INTO a2a_runtime_tasks (tenant_id,job_id,principal_id,message_key,context_id)
                    VALUES (%s,%s,%s,%s,%s)
                    """,
                    (self.actor.tenant_id, row["id"], self.actor.id, message_key, context_id),
                )
                append_event(conn, self.actor.tenant_id, self.actor.id, "a2a.task.submitted", row["id"], {
                    "policy_version": version, "operation": OPERATION, "decision": decision.effect,
                })
                return
            linked = conn.execute(
                """
                SELECT context_id FROM a2a_runtime_tasks
                WHERE tenant_id = %s AND job_id = %s AND principal_id = %s AND message_key = %s
                """,
                (self.actor.tenant_id, row["id"], self.actor.id, message_key),
            ).fetchone()
            if not linked:
                raise _ProtocolError(-32602, "Message ID is already occupied by another runtime entry point")
            context_id = linked["context_id"]

        try:
            row = self.runtime.submit(self.actor, job, on_admitted=admit)
        except RuntimeErrorResponse as error:
            raise _runtime_error(error) from error
        return _task(row, context_id)

    def get(self, task_id: str) -> dict:
        if not _JOB_ID.fullmatch(task_id):
            raise _task_missing()
        with self.db.transaction(self.actor.tenant_id) as conn:
            self._subject(conn)
            row = conn.execute(
                _TASK_ROWS + " AND j.id = %s", (self.actor.tenant_id, self.actor.id, task_id),
            ).fetchone()
            if not row:
                raise _task_missing()
            return _task(row, row["context_id"])

    def cancel(self, task_id: str) -> dict:
        prior = self.get(task_id)
        try:
            row = self.runtime.cancel(self.actor, task_id, self.actor.id)
        except RuntimeErrorResponse as error:
            raise _runtime_error(error) from error
        return _task(row, prior["contextId"])

    def list(self, params: _List) -> dict:
        native = next((status for status, protocol in _NATIVE_STATUS.items() if protocol == params.status), "")
        try:
            after = _parse_timestamp(params.statusTimestampAfter) if params.statusTimestampAfter else None
            cursor_key = sha256(json_bytes([
                self.actor.tenant_id, self.actor.id, params.contextId, params.status, params.statusTimestampAfter,
            ])).hexdigest()
            timestamp, task_id = _decode_cursor(params.pageToken, cursor_key)
        except (ValueError, TypeError, UnicodeError, binascii.Error, RecursionError) as error:
            raise _ProtocolError(-32602, "Invalid task page token or timestamp") from error
        query = _TASK_ROWS + """
            AND (%s::text IS NULL OR t.context_id = %s)
            AND (%s::text IS NULL OR j.status = %s)
            AND (%s::timestamptz IS NULL OR j.updated_at >= %s)
        """
        filters = (
            self.actor.tenant_id, self.actor.id, params.contextId, params.contextId,
            native or ("unsupported" if params.status else None),
            native or ("unsupported" if params.status else None), after, after,
        )
        with self.db.transaction(self.actor.tenant_id) as conn:
            self._subject(conn)
            count = conn.execute("SELECT count(*) AS total FROM (" + query + ") matched", filters).fetchone()["total"]
            rows = conn.execute(
                query + """
                    AND (%s::timestamptz IS NULL OR (j.updated_at, j.id) < (%s, %s))
                    ORDER BY j.updated_at DESC, j.id DESC LIMIT %s
                """,
                (*filters, timestamp, timestamp, task_id, params.pageSize + 1),
            ).fetchall()
        cursor = ""
        if len(rows) > params.pageSize:
            rows.pop()
            marker = json_bytes([_timestamp(rows[-1]["updated_at"]), rows[-1]["id"], cursor_key])
            cursor = base64.urlsafe_b64encode(marker).decode("ascii")
        return {
            "tasks": [_task(row, row["context_id"], include_artifacts=params.includeArtifacts) for row in rows],
            "pageSize": params.pageSize, "nextPageToken": cursor, "totalSize": count,
        }


def _decode_cursor(token: str, cursor_key: str) -> tuple[datetime | None, str | None]:
    if not token:
        return None, None
    data = parse_json(base64.b64decode(token, altchars=b"-_", validate=True))
    if (
        not isinstance(data, list) or len(data) != 3 or data[2] != cursor_key
        or not isinstance(data[0], str) or not isinstance(data[1], str) or not _JOB_ID.fullmatch(data[1])
    ):
        raise ValueError("Invalid cursor")
    return _parse_timestamp(data[0]), data[1]


def _card(endpoint: str) -> dict:
    return {
        "name": "Syndra Digest Verification",
        "description": "Submit a bounded JSON digest verification job and read its native task status.",
        "version": "1",
        "capabilities": {"streaming": False, "pushNotifications": False, "extendedAgentCard": False},
        "supportedInterfaces": [{"protocolBinding": "JSONRPC", "protocolVersion": WIRE_VERSION, "url": endpoint}],
        "securitySchemes": {"workloadBearer": {"httpAuthSecurityScheme": {"scheme": "Bearer"}}},
        "securityRequirements": [{"schemes": {"workloadBearer": {"list": []}}}],
        "defaultInputModes": ["application/json"], "defaultOutputModes": ["application/json"],
        "skills": [{
            "id": "digest.verify.v1", "name": "Verify JSON digest", "tags": ["verification"],
            "description": "Compute the canonical SHA-256 of a JSON document and compare it with an expected SHA-256.",
        }],
    }


async def _request_body(request: Request) -> dict:
    media = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media != "application/json" or request.headers.get("content-encoding", "identity").lower() != "identity":
        raise _ProtocolError(-32005, "Expected uncompressed application/json", status=415)
    body = bytearray()
    try:
        with anyio.fail_after(8):
            async for chunk in request.stream():
                if len(body) + len(chunk) > MAX_BODY:
                    raise _ProtocolError(-32600, "A2A request exceeds the size limit", status=413)
                body.extend(chunk)
    except (TimeoutError, ClientDisconnect) as error:
        raise _ProtocolError(-32600, "A2A request interrupted", status=408) from error
    try:
        document = parse_json(body)
    except (UnicodeError, ValueError, RecursionError) as error:
        raise _ProtocolError(-32700, "Invalid JSON payload") from error
    if not isinstance(document, dict):
        raise _ProtocolError(-32600, "Expected one JSON-RPC request")
    return document


async def _send(
    request: Request, service: _NativeTasks, form: _Send, waiting: anyio.Semaphore,
) -> dict:
    config = form.configuration
    if config.taskPushNotificationConfig is not None:
        raise _ProtocolError(-32003, "Push notification delivery is unsupported")
    if config.acceptedOutputModes and "application/json" not in config.acceptedOutputModes:
        raise _ProtocolError(-32005, "This skill produces application/json")
    if config.returnImmediately:
        return {"task": await anyio.to_thread.run_sync(service.submit, form)}
    try:
        waiting.acquire_nowait()
    except anyio.WouldBlock as error:
        raise _ProtocolError(-32603, "A2A blocking wait capacity exhausted", status=429) from error
    try:
        task = await anyio.to_thread.run_sync(service.submit, form)
        with anyio.move_on_after(_WAIT_SECONDS):
            while task["status"]["state"] not in _TERMINAL:
                if await request.is_disconnected():
                    break
                await anyio.sleep(0.25)
                task = await anyio.to_thread.run_sync(service.get, task["id"])
            else:
                return {"task": task}
        raise _ProtocolError(
            -32603, "The durable task is available through GetTask",
            status=503, reason="TASK_WAIT_INTERRUPTED", task_id=task["id"],
        )
    finally:
        waiting.release()


def _check_version(request: Request) -> None:
    version = header_value(request.headers, "a2a-version")
    query_versions = [value for key, value in request.query_params.multi_items() if key.lower() == "a2a-version"]
    if len(query_versions) > 1 or (query_versions and version is not None and version != query_versions[0]):
        raise _ProtocolError(-32600, "Ambiguous A2A protocol version")
    if (version or (query_versions[0] if query_versions else "0.3")) != WIRE_VERSION:
        raise _ProtocolError(-32009, "This interface supports A2A 1.0")
    if header_value(request.headers, "a2a-extensions"):
        raise _ProtocolError(-32008, "A2A extensions are unsupported by this interface")


def create_a2a_router(public_endpoint: str, *, preview: bool = False, max_inflight: int = 32) -> APIRouter:
    _validate_endpoint(public_endpoint)
    url = urlsplit(public_endpoint)
    if url.path != RPC_PATH or (url.scheme != "https" and not preview):
        raise ValueError("Configure an HTTPS A2A endpoint at /v1/a2a")
    if max_inflight < 2:
        raise ValueError("A2A requires at least two admission slots")
    router = APIRouter(tags=["A2A"])
    slots = anyio.Semaphore(max_inflight)
    waiting = anyio.Semaphore(min(8, max_inflight // 2))

    @router.get("/.well-known/agent-card.json")
    def a2a_agent_card() -> JSONResponse:
        return JSONResponse(_card(public_endpoint), headers={"cache-control": "public, max-age=300"})

    @router.post(RPC_PATH)
    async def a2a_jsonrpc(request: Request) -> JSONResponse:
        request_id = None
        acquired = False
        try:
            try:
                slots.acquire_nowait()
                acquired = True
            except anyio.WouldBlock as error:
                raise _ProtocolError(-32603, "A2A admission capacity exhausted", status=429) from error
            try:
                bearer = header_value(request.headers, "authorization")
            except ValueError as error:
                raise _ProtocolError(-32600, "Ambiguous authorization", status=400) from error
            if not bearer:
                raise _ProtocolError(-32004, "A valid A2A workload credential is required", status=401)
            actor = await anyio.to_thread.run_sync(require_principal, request)
            actor.require("service_agent")
            wire = await _request_body(request)
            candidate = wire.get("id")
            if type(candidate) not in (str, int) or (isinstance(candidate, str) and len(candidate) > 128):
                raise _ProtocolError(-32600, "A valid JSON-RPC request ID is required")
            request_id = candidate
            _check_version(request)
            method = wire.get("method")
            if (
                wire.get("jsonrpc") != "2.0" or not isinstance(method, str)
                or set(wire) - {"jsonrpc", "id", "method", "params"}
            ):
                raise _ProtocolError(-32600, "Invalid JSON-RPC envelope")
            raw = wire.get("params", {})
            service = _NativeTasks(request, actor)
            if method == "SendMessage":
                form = _Send.model_validate(raw)
                _require_organization(form.tenant, actor)
                result = await _send(request, service, form, waiting)
            elif method == "ListTasks":
                query = _List.model_validate(raw)
                _require_organization(query.tenant, actor)
                result = await anyio.to_thread.run_sync(service.list, query)
            elif method in ("GetTask", "CancelTask"):
                task_form = (_Get if method == "GetTask" else _Cancel).model_validate(raw)
                _require_organization(task_form.tenant, actor)
                operation = service.get if method == "GetTask" else service.cancel
                result = await anyio.to_thread.run_sync(operation, task_form.id)
            elif method in (
                "CreateTaskPushNotificationConfig", "GetTaskPushNotificationConfig",
                "ListTaskPushNotificationConfigs", "DeleteTaskPushNotificationConfig",
            ):
                raise _ProtocolError(-32003, "Push notification delivery is unsupported")
            elif method in ("SendStreamingMessage", "SubscribeToTask", "GetExtendedAgentCard"):
                raise _unsupported()
            else:
                raise _ProtocolError(-32601, "Method not found")
            return JSONResponse(
                {"jsonrpc": "2.0", "id": request_id, "result": result}, headers={"cache-control": "no-store"},
            )
        except _ProtocolError as error:
            return _error(request_id, error)
        except ValidationError:
            return _error(request_id, _ProtocolError(-32602, "Invalid parameters for the digest agent"))
        except ValueError:
            return _error(request_id, _ProtocolError(-32600, "Invalid A2A request metadata"))
        except HTTPException as error:
            if error.status_code == 404:
                return _error(request_id, _task_missing())
            if error.status_code == 401:
                return _error(request_id, _ProtocolError(-32004, "A valid A2A workload credential is required", status=401))
            if error.status_code == 403:
                return _error(request_id, _ProtocolError(-32004, "The workload may not use this task", status=403))
            return _error(request_id, _ProtocolError(-32603, "A2A authority unavailable", status=503))
        except (psycopg.Error, PoolTimeout, TooManyRequests):
            return _error(request_id, _ProtocolError(-32603, "A2A authority unavailable", status=503))
        finally:
            if acquired:
                slots.release()

    return router
