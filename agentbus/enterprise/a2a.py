"""A tenant-governed client for a configured A2A 1.0 JSON-RPC peer."""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
import re
from time import monotonic
from typing import Any

import httpx

from .gateway.wire import json_bytes, parse_json
from .sdk import ControlPlaneClient, ControlPlaneError, _validate_endpoint
from .telemetry import trace_context

OPERATION = "a2a.message.send"
GET_TASK_OPERATION = "a2a.task.get"
CANCEL_TASK_OPERATION = "a2a.task.cancel"
WIRE_VERSION = "1.0"
MAX_MESSAGE = 32 * 1024
MAX_RESPONSE = 512 * 1024
_TASK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_TASK_STATES = frozenset({
    "TASK_STATE_UNSPECIFIED", "TASK_STATE_SUBMITTED", "TASK_STATE_WORKING",
    "TASK_STATE_COMPLETED", "TASK_STATE_FAILED", "TASK_STATE_CANCELED",
    "TASK_STATE_INPUT_REQUIRED", "TASK_STATE_REJECTED", "TASK_STATE_AUTH_REQUIRED",
})


class A2ASendError(RuntimeError):
    def __init__(self, action_id: str, state: str):
        super().__init__(f"A2A action {action_id} is {state}")
        self.action_id = action_id
        self.state = state


@dataclass(frozen=True)
class A2AReply:
    action_id: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class GovernedA2AClient:
    control: ControlPlaneClient = field(repr=False)
    agent_id: str
    peer: str
    endpoint: str
    peer_credential: str | None = field(default=None, repr=False)

    def __post_init__(self):
        _validate_endpoint(self.endpoint)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", self.peer):
            raise ValueError("Use a reviewed A2A peer identifier")
        if self.peer_credential is not None and (
            not 1 <= len(self.peer_credential) <= 8192 or any(not 33 <= ord(c) <= 126 for c in self.peer_credential)
        ):
            raise ValueError("Invalid A2A peer credential")

    def send_message(self, text: str, *, idempotency_key: str) -> A2AReply:
        encoded = text.encode("utf-8")
        if not 1 <= len(encoded) <= MAX_MESSAGE:
            raise ValueError("A2A message must contain 1 to 32768 UTF-8 bytes")
        return self._governed_call(
            "SendMessage", OPERATION, f"a2a:{self.peer}", {"message_sha256": sha256(encoded).hexdigest()},
            idempotency_key, {"text": text},
        )

    def get_task(self, task_id: str, *, idempotency_key: str) -> A2AReply:
        """Read one remote task after acquiring an explicit action permit."""
        return self._task_call("GetTask", GET_TASK_OPERATION, task_id, idempotency_key)

    def cancel_task(self, task_id: str, *, idempotency_key: str) -> A2AReply:
        """Request cancellation through its separately authorized policy operation."""
        return self._task_call("CancelTask", CANCEL_TASK_OPERATION, task_id, idempotency_key)

    def _task_call(self, method: str, operation: str, task_id: str, key: str) -> A2AReply:
        if not _TASK_ID.fullmatch(task_id):
            raise ValueError("Invalid A2A task identifier")
        params: dict[str, str | int] = {"id": task_id}
        if method == "GetTask":
            params["historyLength"] = 0
        return self._governed_call(
            method, operation, f"a2a:{self.peer}:task:{task_id}", {"task_id": task_id}, key, params,
        )

    def _governed_call(
        self, method: str, operation: str, resource: str, intent: dict, key: str, params: dict,
    ) -> A2AReply:
        action = self.control.submit(self.agent_id, operation, resource, {
            "protocol_version": WIRE_VERSION,
            "peer_endpoint_sha256": sha256(self.endpoint.encode("utf-8")).hexdigest(),
            **intent,
        }, key)
        action_id = action["id"]
        if action["state"] != "READY":
            raise A2ASendError(action_id, action["state"])
        try:
            self.control.dispatch(action_id)
        except httpx.HTTPError:
            # The peer must not receive the operation until the permit is confirmed.
            raise A2ASendError(action_id, "DISPATCH_PERMIT_UNCONFIRMED") from None
        if method == "SendMessage":
            params = {"message": {
                "role": "ROLE_USER", "messageId": action_id, "parts": [{"text": params["text"]}],
            }}
        try:
            answer = self._send(method, params, action_id)
        except (httpx.HTTPError, ValueError, RecursionError):
            self._record(action_id, {"source": "a2a.jsonrpc", "response": "unknown"}, uncertain=True)
            raise A2ASendError(action_id, "UNCERTAIN") from None
        self._record(action_id, {
            "source": "a2a.jsonrpc", "response": next(iter(answer)),
            "response_sha256": sha256(json_bytes(answer, sort_keys=True)).hexdigest(),
        })
        return A2AReply(action_id, answer)

    def _record(self, action_id: str, result: dict, *, uncertain: bool = False) -> None:
        try:
            self.control.report(action_id, result, uncertain=uncertain)
        except (httpx.HTTPError, ControlPlaneError):
            # The outbox remains authoritative if the report cannot be stored.
            raise A2ASendError(action_id, "REPORT_UNCONFIRMED") from None

    def _send(self, method: str, params: dict, request_id: str) -> dict:
        headers = {
            "a2a-version": WIRE_VERSION, "accept": "application/json, application/a2a+json",
            "accept-encoding": "identity",
        }
        if self.peer_credential is not None:
            headers["authorization"] = "Bearer " + self.peer_credential
        trace_context.inject(headers)
        document = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        deadline = monotonic() + 10
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=5) as http:
            with http.stream("POST", self.endpoint, headers=headers, json=document) as response:
                response.raise_for_status()
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ValueError("Unsupported A2A response encoding")
                media = response.headers.get("content-type", "").split(";", 1)[0].lower().strip()
                if media not in {"application/json", "application/a2a+json"}:
                    raise ValueError("Unsupported A2A response media type")
                body = bytearray()
                for block in response.iter_raw():
                    if monotonic() > deadline:
                        raise ValueError("A2A response deadline elapsed")
                    if len(body) + len(block) > MAX_RESPONSE:
                        raise ValueError("A2A response exceeds the configured size limit")
                    body.extend(block)
        reply = parse_json(body)
        if (not isinstance(reply, dict) or reply.get("jsonrpc") != "2.0"
                or reply.get("id") != request_id or "error" in reply):
            raise ValueError("Invalid A2A response envelope")
        result = reply.get("result")
        if method in ("GetTask", "CancelTask"):
            status = result.get("status") if isinstance(result, dict) else None
            if (
                not isinstance(result, dict) or result.get("id") != params["id"]
                or not isinstance(status, dict) or not isinstance(status.get("state"), str)
                or status["state"] not in _TASK_STATES
            ):
                raise ValueError("Invalid or mismatched A2A task response")
            return {"task": result}
        if not isinstance(result, dict) or len(result) != 1 or not result.keys() <= {"task", "message"}:
            raise ValueError("Invalid A2A SendMessage response")
        if not isinstance(next(iter(result.values())), dict):
            raise ValueError("Invalid A2A response object")
        return result
