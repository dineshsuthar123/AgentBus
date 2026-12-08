"""Validate a bounded A2A request-scoped event stream."""
from __future__ import annotations

import re
from collections.abc import AsyncIterator
from hashlib import sha256
from typing import Any

import anyio
import httpx

from .gateway.upstream import _chunks, _events
from .gateway.wire import json_bytes

TASK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_CLOSING_STATES = frozenset({
    "TASK_STATE_COMPLETED", "TASK_STATE_FAILED", "TASK_STATE_CANCELED",
    "TASK_STATE_INPUT_REQUIRED", "TASK_STATE_REJECTED", "TASK_STATE_AUTH_REQUIRED",
})
TASK_STATES = _CLOSING_STATES | {
    "TASK_STATE_UNSPECIFIED", "TASK_STATE_SUBMITTED", "TASK_STATE_WORKING",
}
_EVENT_KINDS = {"task", "message", "statusUpdate", "artifactUpdate"}
_MAX_EVENTS = 256


def _identifier(value: Any) -> str:
    if not isinstance(value, str) or TASK_ID.fullmatch(value) is None:
        raise ValueError("Invalid A2A stream identity")
    return value


def _status(payload: dict) -> str:
    status = payload.get("status")
    state = status.get("state") if isinstance(status, dict) else None
    if not isinstance(state, str) or state not in TASK_STATES:
        raise ValueError("Invalid A2A stream task status")
    return state


def _require_parts(value: Any) -> None:
    if not isinstance(value, list) or not value:
        raise ValueError("An A2A message or artifact must have parts")
    for part in value:
        if not isinstance(part, dict):
            raise ValueError("Invalid A2A stream part")
        kinds = part.keys() & {"text", "raw", "url", "data"}
        if len(kinds) != 1:
            raise ValueError("Invalid A2A stream part")
        kind, = kinds
        if kind != "data" and not isinstance(part[kind], str):
            raise ValueError("Invalid A2A stream part")


class StreamObservation:
    def __init__(self, requested_task: str | None):
        self.requested_task = requested_task
        self.task_key: tuple[str, str] | None = None
        self.closing: str | None = None
        self.final_snapshot = False
        self.events = 0
        self.digest = sha256()
        self.complete = False

    def _initial(self, kind: str, payload: dict) -> None:
        if kind == "message" and self.requested_task is None:
            _identifier(payload.get("messageId"))
            _identifier(payload.get("contextId"))
            if payload.get("role") != "ROLE_AGENT" or payload.get("taskId"):
                raise ValueError("Invalid A2A direct response")
            _require_parts(payload.get("parts"))
            self.closing = "message"
            return
        if kind != "task":
            raise ValueError("An A2A task stream must start with its task")
        task_id = _identifier(payload.get("id"))
        if self.requested_task is not None and task_id != self.requested_task:
            raise ValueError("A2A subscription returned a different task")
        self.task_key = (task_id, _identifier(payload.get("contextId")))
        state = _status(payload)
        if state in _CLOSING_STATES:
            self.closing = state
            self.final_snapshot = True

    def _update(self, kind: str, payload: dict) -> None:
        if self.task_key is None or kind == "message":
            raise ValueError("Unexpected A2A event after a direct message")
        id_field = "id" if kind == "task" else "taskId"
        if (payload.get(id_field), payload.get("contextId")) != self.task_key:
            raise ValueError("A2A stream changed task or context")
        if kind == "task":
            state = _status(payload)
            if self.final_snapshot or state not in _CLOSING_STATES or self.closing not in (None, state):
                raise ValueError("Unexpected A2A task snapshot")
            self.closing = state
            self.final_snapshot = True
            return
        if self.closing is not None:
            raise ValueError("Unexpected A2A update after the closing state")
        if kind == "statusUpdate":
            state = _status(payload)
            if state in _CLOSING_STATES:
                self.closing = state
            return
        artifact = payload.get("artifact")
        if not isinstance(artifact, dict):
            raise ValueError("Invalid A2A artifact update")
        _identifier(artifact.get("artifactId"))
        _require_parts(artifact.get("parts"))
        for flag in ("append", "lastChunk"):
            if flag in payload and type(payload[flag]) is not bool:
                raise ValueError("Invalid A2A artifact update flag")

    def accept(self, document: Any, action_id: str) -> dict:
        if (not isinstance(document, dict) or document.get("jsonrpc") != "2.0"
                or document.get("id") != action_id or "error" in document):
            raise ValueError("Invalid A2A stream response envelope")
        result = document.get("result")
        if not isinstance(result, dict) or len(result) != 1 or not result.keys() <= _EVENT_KINDS:
            raise ValueError("Invalid A2A stream response")
        kind, payload = next(iter(result.items()))
        if not isinstance(payload, dict) or self.events >= _MAX_EVENTS:
            raise ValueError("Invalid or excessive A2A stream events")
        if self.events == 0:
            self._initial(kind, payload)
        else:
            self._update(kind, payload)
        self.digest.update(json_bytes(result, sort_keys=True) + b"\n")
        self.events += 1
        return result

    async def read(self, response: httpx.Response, action_id: str, deadline: float, maximum: int) -> AsyncIterator[dict]:
        events = _events(_chunks(response, maximum))
        try:
            while True:
                try:
                    with anyio.fail_after(max(0, deadline - anyio.current_time())):
                        document = await anext(events)
                except StopAsyncIteration:
                    if self.closing is None:
                        raise ValueError("A2A stream ended before a closing event") from None
                    self.complete = True
                    return
                yield self.accept(document, action_id)
        finally:
            await events.aclose()
