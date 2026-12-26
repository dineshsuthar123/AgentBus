"""Tenant-scoped MCP enforcement backed by Syndra's action authority."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from time import monotonic
from typing import Any, Protocol
from urllib.parse import urlsplit
from uuid import uuid4

import anyio
import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from jsonschema import Draft202012Validator
from opentelemetry import trace
from starlette.requests import ClientDisconnect

from ..admission import identify_tenant, refusal_headers
from ..telemetry import measure_phase, profile_enabled, record_phase, trace_context
from .catalog import (
    Connector,
    Prompt,
    Resource,
    Tool,
    load_connectors,
    parameter_headers,
)
from .circuit import CircuitOpen, UpstreamAttempt, UpstreamCircuit
from .stream import (
    DownstreamInterrupted,
    ProgressRelay,
    ProgressResponse,
    watch_disconnect,
)
from .subscriptions import METHOD as SUBSCRIPTION_METHOD
from .subscriptions import SubscriptionResponse, SubscriptionTarget, requested_resources
from .upstream import UpstreamError, call_upstream, connector_transport
from .wire import (
    ACCEPT_TYPES,
    MAX_REQUEST_BYTES,
    VERSION,
    GatewayError,
    Message,
    header_value,
    parse_request,
    rpc_result,
    validate_parameter_headers,
)

__all__ = ["Connector", "GatewayAction", "GatewayAuthority", "GatewayIdentity", "create_gateway_router", "load_connectors"]

tracer = trace.get_tracer("syndra.enterprise.gateway")
_CONNECTOR = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_LIST_TO_ACCESS = {
    "tools/list": "tools/call",
    "resources/list": "resources/read",
    "prompts/list": "prompts/get",
}


@dataclass(frozen=True)
class GatewayIdentity:
    tenant: str
    agent_id: str


@dataclass(frozen=True)
class GatewayAction:
    agent_id: str
    operation: str
    resource: str
    arguments: dict[str, Any]
    idempotency_key: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "operation": self.operation,
            "resource": self.resource,
            "arguments": self.arguments,
            "idempotency_key": self.idempotency_key,
        }


class GatewayAuthority(Protocol):
    def authorize(self, bearer: str, resource: str | None = None) -> GatewayIdentity: ...

    def consume_request_budget(self, tenant: str, connector: str, limit: int) -> int: ...

    def evaluate(
        self, bearer: str, action: GatewayAction, resource: str | None = None
    ) -> Mapping[str, Any]: ...

    def submit(
        self, bearer: str, action: GatewayAction, resource: str | None = None
    ) -> Mapping[str, Any]: ...

    def dispatch(self, bearer: str, action_id: str, resource: str | None = None) -> bool: ...

    def complete(
        self, tenant: str, action_id: str, reported: Mapping[str, Any], uncertain: bool
    ) -> None: ...

    def subscription_access(
        self, bearer: str, resource: str | None, identity: GatewayIdentity, target: SubscriptionTarget, opening: bool,
    ) -> tuple[str, ...]: ...


@dataclass
class _Route:
    connector: Connector
    semaphore: anyio.Semaphore = field(init=False)
    fingerprint: str = field(init=False)
    transport: httpx.AsyncHTTPTransport | None = field(default=None, init=False)
    subscription_slots: anyio.Semaphore = field(init=False)
    subscription_transport: httpx.AsyncHTTPTransport | None = field(default=None, init=False)
    circuit: UpstreamCircuit = field(default_factory=UpstreamCircuit, init=False)

    def __post_init__(self) -> None:
        self.semaphore = anyio.Semaphore(self.connector.max_inflight)
        self.subscription_slots = anyio.Semaphore(min(2, self.connector.max_inflight))
        self.fingerprint = self.connector.fingerprint

    def connection_pool(self) -> httpx.AsyncHTTPTransport:
        if self.transport is None:
            self.transport = connector_transport(self.connector.max_inflight)
        return self.transport

    def subscription_pool(self) -> httpx.AsyncHTTPTransport:
        if self.subscription_transport is None:
            self.subscription_transport = connector_transport(min(2, self.connector.max_inflight))
        return self.subscription_transport


@dataclass(frozen=True)
class _Peer:
    identity: GatewayIdentity
    bearer: str = field(repr=False)
    audience: str | None


def _public_url(value: str) -> bool:
    try:
        parts = urlsplit(value)
        return (
            parts.scheme == "https"
            and bool(parts.hostname)
            and parts.username is None
            and parts.password is None
            and not parts.query
            and not parts.fragment
            and all(32 < ord(char) < 127 and char not in '"\\' for char in value)
        )
    except ValueError:
        return False


def _access_name(entry: Tool | Resource | Prompt) -> str:
    return entry.uri if isinstance(entry, Resource) else entry.name


def _preview_action(agent_id: str, route: _Route, operation: str, name: str) -> GatewayAction:
    return GatewayAction(
        agent_id, operation, f"mcp:{route.connector.name}:{name}",
        {"input": {}, "connector_revision": route.fingerprint}, uuid4().hex,
    )


def _expected_arguments(message: Message, entry: Tool | Resource | Prompt) -> dict[str, Any]:
    allowed = {"uri"} if isinstance(entry, Resource) else {"name", "arguments"}
    arguments = message.params.get("arguments", {})
    if set(message.params) - allowed or not isinstance(arguments, dict):
        raise GatewayError(400, -32602, "Unsupported MCP request parameters")
    if isinstance(entry, Tool):
        schema = entry.input_schema
    elif isinstance(entry, Prompt):
        schema = entry.input_schema()
    else:
        return arguments
    if not Draft202012Validator(schema).is_valid(arguments):
        raise GatewayError(400, -32602, "Arguments violate the reviewed MCP schema")
    return arguments


def _idempotency_key(request: Request, message: Message, entry: Tool | Resource | Prompt) -> str:
    try:
        header_key = header_value(request.headers, "idempotency-key")
    except ValueError as error:
        raise GatewayError(400, -32602, "Ambiguous idempotency key") from error
    key = header_key if header_key is not None else message.idempotency_key
    if header_key is not None and message.idempotency_key is not None and header_key != message.idempotency_key:
        raise GatewayError(400, -32602, "Idempotency key mismatch")
    if key is None:
        if isinstance(entry, Tool) and entry.risk == "consequential":
            raise GatewayError(400, -32602, "Consequential MCP calls require an idempotency key")
        return uuid4().hex
    if not isinstance(key, str) or not _IDEMPOTENCY_KEY.fullmatch(key):
        raise GatewayError(400, -32602, "Invalid idempotency key")
    return key


def _action_error(action: Mapping[str, Any], action_id: str) -> GatewayError:
    state = action.get("state", action.get("status"))
    data = {"actionId": action_id}
    if state == "PENDING_APPROVAL":
        return GatewayError(403, 1001, "MCP operation requires approval", data=data)
    if state == "DENIED":
        return GatewayError(403, 1002, "MCP operation denied by policy", data=data)
    if state in ("DEFERRED", "PENDING_VERIFICATION", "REQUIRE_ADDITIONAL_VERIFICATION"):
        return GatewayError(409, 1003, "MCP operation is deferred", data=data)
    return GatewayError(409, 1003, "MCP operation is no longer dispatchable", data=data)


async def _authority_call(method: Any, *args: Any) -> Any:
    try:
        if profile_enabled:
            submitted = monotonic()

            def execute():
                record_phase("gateway.thread_wait", submitted)
                return method(*args)

            with measure_phase(f"gateway.{getattr(method, '__name__', 'authority')}"):
                return await anyio.to_thread.run_sync(execute)
        return await anyio.to_thread.run_sync(method, *args)
    except HTTPException as error:
        if error.status_code in (400, 401, 403, 404, 409, 422, 423, 429):
            message = {
                401: "Invalid or expired MCP credentials",
                403: "MCP access denied",
                404: "MCP resource not found",
                409: "MCP operation conflicts with an existing action",
                423: "MCP operation is restricted by active organizational controls",
                429: "MCP quota exhausted",
            }.get(error.status_code, "MCP action violates the authority contract")
            raise GatewayError(error.status_code, 1005, message) from error
        raise GatewayError(503, 1005, "MCP authority unavailable") from error
    except Exception as error:
        raise GatewayError(503, 1005, "MCP authority unavailable") from error


async def _read_body(request: Request) -> bytes:
    media_type = request.headers.get("content-type", "").split(";", 1)[0].lower().strip()
    if media_type != "application/json" or request.headers.get("content-encoding", "identity").lower() != "identity":
        raise GatewayError(415, -32600, "Expected an uncompressed JSON request")
    accepted = set()
    for value in request.headers.getlist("accept"):
        for item in value.split(","):
            media, *parameters = item.split(";")
            quality = next((part.strip()[2:] for part in parameters if part.strip().lower().startswith("q=")), "1")
            try:
                if 0 < float(quality) <= 1:
                    accepted.add(media.strip().lower())
            except ValueError:
                continue
    if not all(item in accepted for item in ACCEPT_TYPES):
        raise GatewayError(406, -32600, "MCP clients must accept JSON and event streams")
    body = bytearray()
    try:
        with anyio.fail_after(10):
            async for chunk in request.stream():
                if len(body) + len(chunk) > MAX_REQUEST_BYTES:
                    raise GatewayError(413, -32600, "MCP request exceeds the size limit")
                body.extend(chunk)
    except (ClientDisconnect, TimeoutError) as error:
        raise GatewayError(408, -32600, "MCP request interrupted") from error
    return bytes(body)


async def _catalog_result(
    authority: GatewayAuthority, peer: _Peer, route: _Route, message: Message
) -> dict[str, Any]:
    method = _LIST_TO_ACCESS[message.method]
    if message.params:
        raise GatewayError(400, -32602, "The catalog is returned in one bounded page")
    entries = []
    for entry in sorted(route.connector.entries(method), key=_access_name):
        probe = _preview_action(peer.identity.agent_id, route, method, _access_name(entry))
        decision = await _authority_call(authority.evaluate, peer.bearer, probe, peer.audience)
        if decision.get("effect", decision.get("decision")) in {"ALLOW", "REQUIRE_APPROVAL"}:
            entries.append(entry.catalog_entry())
    return {message.method.split("/")[0]: entries, "ttlMs": 0, "cacheScope": "private"}


async def _forward(
    request: Request,
    authority: GatewayAuthority,
    peer: _Peer,
    route: _Route,
    message: Message,
    entry: Tool | Resource | Prompt,
    progress: ProgressRelay | None = None,
) -> dict[str, Any]:
    arguments = _expected_arguments(message, entry)
    bindings = parameter_headers(entry.input_schema) if isinstance(entry, Tool) else {}
    mirrored = validate_parameter_headers(message, request.headers, bindings, arguments)
    key = _idempotency_key(request, message, entry)
    name = _access_name(entry)
    action = GatewayAction(
        peer.identity.agent_id, message.method, f"mcp:{route.connector.name}:{name}",
        {"input": arguments, "connector_revision": route.fingerprint}, key,
    )
    try:
        route.connector.credential()
    except ValueError as error:
        raise GatewayError(503, 1006, "MCP upstream credential unavailable") from error
    try:
        with route.circuit.admit() as attempt:
            return await _dispatch_to_upstream(
                request, authority, peer, route, message, entry, action, mirrored, attempt, progress,
            )
    except CircuitOpen as error:
        raise GatewayError(503, 1006, str(error), retry_after=error.retry_after) from error


async def _dispatch_to_upstream(
    request: Request,
    authority: GatewayAuthority,
    peer: _Peer,
    route: _Route,
    message: Message,
    entry: Tool | Resource | Prompt,
    action: GatewayAction,
    mirrored: dict[str, str],
    attempt: UpstreamAttempt,
    progress: ProgressRelay | None,
) -> dict[str, Any]:
    stored = await _authority_call(authority.submit, peer.bearer, action, peer.audience)
    action_id = stored.get("id")
    if not isinstance(action_id, str) or not action_id:
        raise GatewayError(503, 1005, "MCP authority returned an invalid action")
    if stored.get("state", stored.get("status")) not in ("READY", "APPROVED"):
        raise _action_error(stored, action_id)
    if await request.is_disconnected():
        raise GatewayError(408, 1003, "MCP client disconnected before dispatch")
    allowed = await _authority_call(authority.dispatch, peer.bearer, action_id, peer.audience)
    if allowed is not True:
        raise GatewayError(409, 1003, "MCP dispatch permit was denied", data={"actionId": action_id})

    result = None
    # Namespace the upstream key so caller-controlled keys cannot collide across agents.
    forwarded_key = hashlib.sha256(
        ("syndra-mcp:" + peer.identity.tenant + ":" + action_id).encode("utf-8")
    ).hexdigest()
    try:
        response_error = None
        with anyio.CancelScope() as upstream_scope:
            async with anyio.create_task_group() as group:
                group.start_soon(watch_disconnect, request.receive, upstream_scope)
                try:
                    with tracer.start_as_current_span("syndra.mcp.upstream") as span, measure_phase("gateway.connector"):
                        span.set_attribute("rpc.method", message.method)
                        carrier: dict[str, str] = {}
                        trace_context.inject(carrier)
                        result = await call_upstream(
                            route.connection_pool(), route.connector, entry, message.method, _access_name(entry),
                            action.arguments["input"], mirrored,
                            forwarded_key, carrier.get("traceparent", message.traceparent), progress,
                        )
                except (UpstreamError, DownstreamInterrupted) as error:
                    response_error = error
                finally:
                    group.cancel_scope.cancel()
        if isinstance(response_error, DownstreamInterrupted):
            raise response_error
        if response_error is not None:
            attempt.healthy = False
            raise GatewayError(
                502, 1006, "MCP upstream result could not be established",
                data={"actionId": action_id},
            ) from response_error
        if result is None:
            raise GatewayError(408, 1006, "MCP client disconnected after dispatch", data={"actionId": action_id})
        attempt.healthy = True
        return result
    finally:
        # A network failure cannot establish whether the peer applied the operation.
        # Persist only the reported status. No tool payload or upstream metadata is audited here.
        with anyio.CancelScope(shield=True):
            await _authority_call(
                authority.complete, peer.identity.tenant, action_id,
                {"source": "mcp", "upstream_reported_error": result.get("isError", False)}
                if result is not None else {"source": "mcp", "upstream_response": "unknown"},
                result is None,
            )


async def _subscription_response(
    authority: GatewayAuthority,
    peer: _Peer,
    route: _Route,
    message: Message,
    global_slots: anyio.Semaphore,
    render_error: Callable[[GatewayError], Response],
) -> SubscriptionResponse:
    resources = requested_resources(message, route.connector)
    try:
        global_slots.acquire_nowait()
    except anyio.WouldBlock as error:
        raise GatewayError(429, 1004, "MCP subscription concurrency limit reached") from error
    try:
        route.subscription_slots.acquire_nowait()
    except anyio.WouldBlock as error:
        global_slots.release()
        raise GatewayError(429, 1004, "MCP connector subscription concurrency limit reached") from error

    def release() -> None:
        route.subscription_slots.release()
        global_slots.release()

    async def check_access(uris: tuple[str, ...], *, opening: bool = False) -> tuple[str, ...]:
        target = SubscriptionTarget(route.connector.name, route.fingerprint, uris)
        permitted = await _authority_call(
            authority.subscription_access, peer.bearer, peer.audience, peer.identity, target, opening,
        )
        if (
            not isinstance(permitted, tuple) or any(not isinstance(uri, str) or uri not in uris for uri in permitted)
            or len(set(permitted)) != len(permitted)
        ):
            raise GatewayError(503, 1005, "MCP authority returned an invalid subscription decision")
        return permitted

    try:
        permitted = await check_access(resources, opening=True)
        return SubscriptionResponse(
            message.request_id, route.connector, route.subscription_pool(),
            permitted, check_access, render_error, release,
        )
    except BaseException:
        release()
        raise


def create_gateway_router(
    authority: GatewayAuthority,
    connectors: tuple[Connector, ...],
    *,
    public_base_url: str | None = None,
    oauth_issuer: str | None = None,
    allowed_origins: tuple[str, ...] = (),
    max_inflight: int = 64,
) -> APIRouter:
    """Create an authenticated, current-revision MCP endpoint for each reviewed route."""
    if bool(public_base_url) != bool(oauth_issuer):
        raise ValueError("Configure the OAuth issuer and public resource URL together")
    if public_base_url and (not _public_url(public_base_url) or urlsplit(public_base_url).path.rstrip("/")):
        raise ValueError("The public MCP base URL must be an HTTPS origin")
    if oauth_issuer and not _public_url(oauth_issuer):
        raise ValueError("The MCP OAuth issuer must be an HTTPS URL")
    if max_inflight < 1:
        raise ValueError("MCP concurrency must be positive")
    base_url = public_base_url.rstrip("/") if public_base_url else None
    routes = {(row.tenant, row.name): _Route(row) for row in connectors}

    @asynccontextmanager
    async def lifespan(_):
        try:
            yield
        finally:
            for reviewed in routes.values():
                if reviewed.transport is not None:
                    await reviewed.transport.aclose()
                    reviewed.transport = None
                if reviewed.subscription_transport is not None:
                    await reviewed.subscription_transport.aclose()
                    reviewed.subscription_transport = None

    router = APIRouter(lifespan=lifespan)
    global_slots = anyio.Semaphore(max_inflight)
    subscription_slots = anyio.Semaphore(min(8, max_inflight))

    @router.get("/.well-known/oauth-protected-resource/v1/mcp/{connector_name}", include_in_schema=False)
    def resource_metadata(connector_name: str) -> JSONResponse:
        if not base_url or not any(row.name == connector_name and row.enabled for row in connectors):
            raise HTTPException(404, "MCP resource not found")
        return JSONResponse({
            "resource": f"{base_url}/v1/mcp/{connector_name}",
            "authorization_servers": [oauth_issuer],
            "scopes_supported": ["mcp"],
            "bearer_methods_supported": ["header"],
        })

    @router.post("/v1/mcp/{connector_name}")
    async def mcp(connector_name: str, request: Request) -> Response:
        if not _CONNECTOR.fullmatch(connector_name):
            return JSONResponse(
                GatewayError(404, 1002, "MCP connector not found").message(), status_code=404,
                headers={"cache-control": "no-store"},
            )
        audience = f"{base_url}/v1/mcp/{connector_name}" if base_url else None
        request_id = None
        global_slot_acquired = False
        route_slot_acquired = False
        delegated_slots = False

        def release_slots() -> None:
            if route_slot_acquired:
                route.semaphore.release()
            if global_slot_acquired:
                global_slots.release()

        def render_error(error: GatewayError) -> JSONResponse:
            if error.request_id is None:
                error.request_id = request_id
            headers = {"cache-control": "no-store"}
            if error.status == 401:
                challenge = "Bearer"
                if base_url:
                    challenge += f' resource_metadata="{base_url}/.well-known/oauth-protected-resource/v1/mcp/{connector_name}", scope="mcp"'
                headers["www-authenticate"] = challenge
            elif error.retry_after is not None:
                headers["retry-after"] = str(error.retry_after)
            elif error.status == 429:
                headers["retry-after"] = "1"
            return JSONResponse(error.message(), status_code=error.status, headers=headers)

        try:
            try:
                global_slots.acquire_nowait()
                global_slot_acquired = True
            except anyio.WouldBlock as error:
                raise GatewayError(429, 1004, "MCP gateway concurrency limit reached") from error
            try:
                origin = header_value(request.headers, "origin")
                if origin is not None and origin not in allowed_origins:
                    raise ValueError("Unapproved origin")
            except ValueError as error:
                raise GatewayError(403, 1002, "MCP origin denied") from error
            try:
                authorization = header_value(request.headers, "authorization") or ""
            except ValueError as error:
                raise GatewayError(400, 1005, "Ambiguous MCP authorization") from error
            scheme, _, bearer = authorization.partition(" ")
            if scheme.lower() != "bearer" or not bearer or len(bearer) > 8192 or any(char.isspace() for char in bearer):
                raise GatewayError(401, 1005, "MCP bearer credential required")
            identity = await _authority_call(authority.authorize, bearer, audience)
            refusal = identify_tenant(request.scope, identity.tenant)
            if refusal is not None:
                response = render_error(GatewayError(429, 1004, "Enterprise admission limit reached"))
                response.headers.update(refusal_headers(refusal))
                return response
            peer = _Peer(identity, bearer, audience)
            route = routes.get((identity.tenant, connector_name))
            if route is None or not route.connector.enabled:
                raise GatewayError(404, 1002, "MCP connector not found")
            try:
                route.semaphore.acquire_nowait()
                route_slot_acquired = True
            except anyio.WouldBlock as error:
                raise GatewayError(429, 1004, "MCP connector concurrency limit reached") from error
            retry_after = await _authority_call(
                authority.consume_request_budget, identity.tenant, connector_name, route.connector.requests_per_minute,
            )
            if type(retry_after) is not int or not 0 <= retry_after <= 60:
                raise GatewayError(503, 1005, "MCP authority returned an invalid quota decision")
            if retry_after:
                raise GatewayError(429, 1004, "MCP connector quota exhausted", retry_after=retry_after)
            message = parse_request(await _read_body(request), request.headers)
            request_id = message.request_id
            if message.method in ("server/discover", "ping"):
                if message.params:
                    raise GatewayError(400, -32602, "Unexpected MCP request parameters")
                result = {}
                if message.method == "server/discover":
                    result = {
                        "supportedVersions": [VERSION],
                        "capabilities": {
                            name: {} for name in ("tools", "resources", "prompts")
                            if getattr(route.connector, name)
                        },
                        "ttlMs": 0,
                        "cacheScope": "private",
                    }
                    if route.connector.allow_resource_subscriptions:
                        result["capabilities"]["resources"]["subscribe"] = True
            elif message.method == SUBSCRIPTION_METHOD:
                if not route.connector.allow_resource_subscriptions:
                    raise GatewayError(404, -32601, "MCP method not found")
                validate_parameter_headers(message, request.headers, {}, {})
                return await _subscription_response(authority, peer, route, message, subscription_slots, render_error)
            elif message.method in _LIST_TO_ACCESS:
                result = await _catalog_result(authority, peer, route, message)
            elif message.method in _LIST_TO_ACCESS.values():
                entry = next(
                    (item for item in route.connector.entries(message.method) if _access_name(item) == message.name),
                    None,
                )
                if entry is None:
                    raise GatewayError(400, -32602, "The MCP target is outside the reviewed catalog")
                parent = trace_context.extract(request.headers)
                transport_span = trace.get_current_span(parent).get_span_context()
                if not transport_span.is_valid:
                    parent = trace_context.extract({"traceparent": message.traceparent}) if message.traceparent else None
                elif trace.get_current_span().get_span_context().trace_id == transport_span.trace_id:
                    parent = None
                async def execute(progress: ProgressRelay | None = None) -> dict[str, Any]:
                    with tracer.start_as_current_span("syndra.mcp.action", context=parent):
                        return await _forward(request, authority, peer, route, message, entry, progress)

                if message.progress_token is not None:
                    stream = ProgressResponse(
                        message.request_id, message.progress_token, execute, render_error, release_slots,
                    )
                    delegated_slots = True
                    return stream
                result = await execute()
            else:
                raise GatewayError(404, -32601, "MCP method not found")
            return JSONResponse(rpc_result(request_id, result), headers={"cache-control": "no-store"})
        except GatewayError as error:
            return render_error(error)
        finally:
            if not delegated_slots:
                release_slots()

    return router
