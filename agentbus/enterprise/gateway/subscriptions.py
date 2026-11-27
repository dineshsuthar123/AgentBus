"""Bounded, policy-filtered MCP resource update subscriptions."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import anyio
import httpx
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from ..telemetry import trace_context
from .catalog import Connector
from .stream import DownstreamInterrupted, watch_disconnect
from .upstream import UpstreamError, _chunks, _events
from .wire import META_CAPABILITIES, META_CLIENT, META_VERSION, VERSION, GatewayError, Message, json_bytes


METHOD = "subscriptions/listen"
ACKNOWLEDGED = "notifications/subscriptions/acknowledged"
RESOURCE_UPDATED = "notifications/resources/updated"
SUBSCRIPTION_ID = "io.modelcontextprotocol/subscriptionId"
MAX_RESOURCES = 16
SUBSCRIPTION_SECONDS = 60
_WRITE_SECONDS = 2
_KEEPALIVE_SECONDS = 10


@dataclass(frozen=True)
class SubscriptionTarget:
    connector: str
    revision: str
    uris: tuple[str, ...]


def requested_resources(message: Message, connector: Connector) -> tuple[str, ...]:
    filters = message.params.get("notifications")
    if set(message.params) != {"notifications"} or not isinstance(filters, dict) or message.progress_token is not None:
        raise GatewayError(400, -32602, "Invalid MCP subscription filters")
    for flag in ("toolsListChanged", "promptsListChanged", "resourcesListChanged"):
        if flag in filters and type(filters[flag]) is not bool:
            raise GatewayError(400, -32602, "Invalid MCP subscription filters")
    requested = filters.get("resourceSubscriptions", [])
    if (
        not isinstance(requested, list) or len(requested) > MAX_RESOURCES
        or any(not isinstance(uri, str) or not 1 <= len(uri) <= 300 for uri in requested)
    ):
        raise GatewayError(400, -32602, "Invalid MCP resource subscription list")
    reviewed = {entry.uri for entry in connector.resources}
    return tuple(uri for uri in dict.fromkeys(requested) if uri in reviewed)


def _notification(method: str, request_id: str | int, **params: Any) -> dict:
    return {
        "jsonrpc": "2.0", "method": method,
        "params": {**params, "_meta": {SUBSCRIPTION_ID: request_id}},
    }


def _notification_params(value: Any, request_id: str, method: str) -> dict | None:
    if (
        not isinstance(value, dict) or value.get("jsonrpc") != "2.0" or value.get("method") != method
        or {"id", "result", "error"} & value.keys()
    ):
        return None
    params = value.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    return params if isinstance(meta, dict) and meta.get(SUBSCRIPTION_ID) == request_id else None


def _acknowledged_resources(value: Any, request_id: str, requested: tuple[str, ...]) -> tuple[str, ...]:
    params = _notification_params(value, request_id, ACKNOWLEDGED)
    filters = params.get("notifications") if params else None
    uris = filters.get("resourceSubscriptions", []) if isinstance(filters, dict) else None
    if (
        not isinstance(uris, list) or len(uris) > len(requested)
        or any(not isinstance(uri, str) or uri not in requested for uri in uris)
        or len(set(uris)) != len(uris)
    ):
        raise UpstreamError("Invalid MCP upstream subscription acknowledgment")
    return tuple(uris)


def _complete(value: Any, request_id: str) -> bool:
    if (
        not isinstance(value, dict) or value.get("jsonrpc") != "2.0" or value.get("id") != request_id
        or "error" in value or "method" in value
    ):
        return False
    result = value.get("result")
    meta = result.get("_meta") if isinstance(result, dict) else None
    return (
        isinstance(meta, dict) and meta.get(SUBSCRIPTION_ID) == request_id
        and result.get("resultType") == "complete"
    )


@asynccontextmanager
async def _open_subscription(
    transport: httpx.AsyncHTTPTransport, connector: Connector, uris: tuple[str, ...],
) -> AsyncIterator[tuple[str, tuple[str, ...], AsyncIterator[Any]]]:
    request_id = uuid4().hex
    trace_headers: dict[str, str] = {}
    trace_context.inject(trace_headers)
    outbound = {
        "jsonrpc": "2.0", "id": request_id, "method": METHOD,
        "params": {
            "notifications": {"resourceSubscriptions": list(uris)},
            "_meta": {
                META_VERSION: VERSION, META_CAPABILITIES: {},
                META_CLIENT: {"name": "Syndra Guard", "version": "1"},
                **trace_headers,
            },
        },
    }
    headers = {
        "content-type": "application/json", "accept": "application/json, text/event-stream",
        "accept-encoding": "identity", "mcp-protocol-version": VERSION, "mcp-method": METHOD,
        **trace_headers,
    }
    response = None
    try:
        with anyio.fail_after(connector.timeout_seconds):
            credential = connector.credential()
            if credential is not None:
                headers["authorization"] = "Bearer " + credential.get_secret_value()
            outgoing = httpx.Request("POST", connector.endpoint, content=json_bytes(outbound), headers=headers)
            response = await transport.handle_async_request(outgoing)
            response.request = outgoing
            media = response.headers.get("content-type", "").split(";", 1)[0].lower().strip()
            if (
                response.status_code != 200 or media != "text/event-stream"
                or response.headers.get("content-encoding", "identity").lower() != "identity"
            ):
                raise UpstreamError("Upstream did not open an MCP event stream")
            events = _events(_chunks(response, connector.max_response_bytes))
            honored = _acknowledged_resources(await anext(events, None), request_id, uris)
        yield request_id, honored, events
    except (TimeoutError, httpx.HTTPError, RecursionError, ValueError, UnicodeError) as error:
        raise UpstreamError("MCP upstream subscription failed") from error
    finally:
        if response is not None:
            with anyio.CancelScope(shield=True):
                await response.aclose()


class SubscriptionResponse(Response):
    """Relay one bounded SSE exchange using the downstream request ID and current policy."""

    def __init__(
        self,
        request_id: str | int,
        connector: Connector,
        transport: httpx.AsyncHTTPTransport,
        resources: tuple[str, ...],
        check_access: Callable[[tuple[str, ...]], Awaitable[tuple[str, ...]]],
        render_error: Callable[[GatewayError], Response],
        release_slots: Callable[[], None],
    ) -> None:
        super().__init__(media_type="text/event-stream", headers={
            "cache-control": "no-store", "x-accel-buffering": "no",
        })
        del self.headers["content-length"]
        self._request_id = request_id
        self._connector = connector
        self._transport = transport
        self._resources = resources
        self._check_access = check_access
        self._render_error = render_error
        self._release_slots = release_slots

    async def _relay(self, send_frame: Callable[[dict, bool], Awaitable[None]]) -> None:
        if not self._resources:
            await send_frame(_notification(ACKNOWLEDGED, self._request_id, notifications={}), True)
            return
        async with _open_subscription(self._transport, self._connector, self._resources) as (upstream_id, uris, events):
            uris = await self._check_access(uris)
            acknowledged = {"resourceSubscriptions": list(uris)} if uris else {}
            await send_frame(_notification(ACKNOWLEDGED, self._request_id, notifications=acknowledged), True)
            if not uris:
                return
            async for event in events:
                if _complete(event, upstream_id):
                    return
                params = _notification_params(event, upstream_id, RESOURCE_UPDATED)
                uri = params.get("uri") if params else None
                if isinstance(uri, str) and uri in uris and await self._check_access((uri,)):
                    await send_frame(_notification(RESOURCE_UPDATED, self._request_id, uri=uri), True)
            raise UpstreamError("MCP upstream subscription ended unexpectedly")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        started = False
        closed = False
        acknowledged = anyio.Event()
        write_lock = anyio.Lock()

        async def write(body: bytes, more_body: bool) -> None:
            nonlocal started, closed
            try:
                with anyio.fail_after(_WRITE_SECONDS):
                    async with write_lock:
                        if closed:
                            return
                        if not started:
                            await send({"type": "http.response.start", "status": 200, "headers": self.raw_headers})
                            started = True
                        await send({"type": "http.response.body", "body": body, "more_body": more_body})
                        closed = not more_body
            except (OSError, TimeoutError) as error:
                raise DownstreamInterrupted from error

        async def send_frame(message: dict, more_body: bool) -> None:
            await write(b"data: " + json_bytes(message) + b"\n\n", more_body)
            if message.get("method") == ACKNOWLEDGED:
                acknowledged.set()

        async def keepalive(downstream: anyio.CancelScope) -> None:
            await acknowledged.wait()
            while True:
                await anyio.sleep(_KEEPALIVE_SECONDS)
                try:
                    await write(b": keepalive\n\n", True)
                except DownstreamInterrupted:
                    downstream.cancel()
                    return

        async def finish() -> None:
            await send_frame({
                "jsonrpc": "2.0", "id": self._request_id,
                "result": {"resultType": "complete", "_meta": {SUBSCRIPTION_ID: self._request_id}},
            }, False)

        async def serve() -> None:
            try:
                with anyio.move_on_after(SUBSCRIPTION_SECONDS):
                    await self._relay(send_frame)
                if not acknowledged.is_set():
                    raise UpstreamError("MCP subscription ended before acknowledgment")
            except (GatewayError, UpstreamError) as error:
                if acknowledged.is_set() and isinstance(error, GatewayError) and error.status in (401, 403, 423):
                    await finish()
                elif started:
                    await write(b"", False)
                else:
                    with anyio.move_on_after(_WRITE_SECONDS):
                        if isinstance(error, UpstreamError):
                            error = GatewayError(502, 1006, "MCP upstream subscription could not be established")
                        await self._render_error(error)(scope, receive, send)
            else:
                await finish()

        try:
            with anyio.CancelScope() as downstream:
                async with anyio.create_task_group() as group:
                    group.start_soon(watch_disconnect, receive, downstream)
                    group.start_soon(keepalive, downstream)
                    try:
                        await serve()
                    except (DownstreamInterrupted, OSError):
                        pass
                    finally:
                        group.cancel_scope.cancel()
        finally:
            self._release_slots()
