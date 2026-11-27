"""Bounded, request-scoped downstream progress for Streamable HTTP."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import uuid4

import anyio
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from .wire import GatewayError, json_bytes, rpc_result


_WRITE_DEADLINE_SECONDS = 2
_MAX_PROGRESS = 64


class DownstreamInterrupted(Exception):
    """The downstream peer disconnected or exceeded its write deadline."""


async def watch_disconnect(receive: Receive, scope: anyio.CancelScope) -> None:
    while (await receive())["type"] != "http.disconnect":
        pass
    scope.cancel()


class ProgressRelay:
    """Match an isolated upstream token and re-emit only reviewed numeric progress."""

    def __init__(self, client_token: str | int, send: Callable[[dict], Awaitable[None]]) -> None:
        self.upstream_token = uuid4().hex
        self._client_token = client_token
        self._send = send
        self._last: int | float | None = None
        self._count = 0

    async def relay(self, event: dict[str, Any]) -> None:
        params = event.get("params")
        if self._count >= _MAX_PROGRESS or not isinstance(params, dict):
            return
        if params.get("progressToken") != self.upstream_token or {"result", "error"} & event.keys():
            return
        progress = params.get("progress")
        if type(progress) not in (int, float) or progress < 0 or (self._last is not None and progress <= self._last):
            return
        reviewed = {"progressToken": self._client_token, "progress": progress}
        total = params.get("total")
        if type(total) in (int, float) and total >= progress:
            reviewed["total"] = total
        self._last = progress
        self._count += 1
        await self._send({"jsonrpc": "2.0", "method": "notifications/progress", "params": reviewed})


class ProgressResponse(Response):
    """Delay SSE headers until a governed exchange yields its first valid frame."""

    def __init__(
        self,
        request_id: str | int,
        token: str | int,
        execute: Callable[[ProgressRelay], Awaitable[dict[str, Any]]],
        render_error: Callable[[GatewayError], Response],
        release_slots: Callable[[], None],
    ) -> None:
        super().__init__(media_type="text/event-stream", headers={
            "cache-control": "no-store", "x-accel-buffering": "no",
        })
        del self.headers["content-length"]
        self._request_id = request_id
        self._token = token
        self._execute = execute
        self._render_error = render_error
        self._release_slots = release_slots

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        started = False

        async def write_frame(message: dict, *, more_body: bool) -> None:
            nonlocal started
            try:
                with anyio.fail_after(_WRITE_DEADLINE_SECONDS):
                    if not started:
                        await send({"type": "http.response.start", "status": 200, "headers": self.raw_headers})
                        started = True
                    await send({
                        "type": "http.response.body",
                        "body": b"data: " + json_bytes(message) + b"\n\n",
                        "more_body": more_body,
                    })
            except (TimeoutError, OSError) as error:
                raise DownstreamInterrupted from error

        async def progress(message: dict) -> None:
            await write_frame(message, more_body=True)

        try:
            try:
                result = await self._execute(ProgressRelay(self._token, progress))
            except GatewayError as error:
                # An HTTP disconnect is the request's cancellation signal.
                if error.status == 408:
                    return
                if started:
                    error.request_id = self._request_id
                    await write_frame(error.message(), more_body=False)
                else:
                    with anyio.move_on_after(_WRITE_DEADLINE_SECONDS):
                        await self._render_error(error)(scope, receive, send)
            else:
                await write_frame(rpc_result(self._request_id, result), more_body=False)
        except (DownstreamInterrupted, OSError):
            return
        finally:
            self._release_slots()
