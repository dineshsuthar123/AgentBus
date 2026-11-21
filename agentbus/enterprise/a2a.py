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
WIRE_VERSION = "1.0"
MAX_MESSAGE = 32 * 1024
MAX_RESPONSE = 512 * 1024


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
        action = self.control.submit(self.agent_id, OPERATION, "a2a:" + self.peer, {
            "protocol_version": WIRE_VERSION, "message_sha256": sha256(encoded).hexdigest(),
            "peer_endpoint_sha256": sha256(self.endpoint.encode("utf-8")).hexdigest(),
        }, idempotency_key)
        action_id = action["id"]
        if action["state"] != "READY":
            raise A2ASendError(action_id, action["state"])
        self.control.dispatch(action_id)
        try:
            answer = self._send(text, action_id)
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

    def _send(self, text: str, request_id: str) -> dict:
        headers = {
            "a2a-version": WIRE_VERSION, "accept": "application/json, application/a2a+json",
            "accept-encoding": "identity",
        }
        if self.peer_credential is not None:
            headers["authorization"] = "Bearer " + self.peer_credential
        trace_context.inject(headers)
        document = {
            "jsonrpc": "2.0", "id": request_id, "method": "SendMessage",
            "params": {"message": {"role": "ROLE_USER", "messageId": request_id, "parts": [{"text": text}]}},
        }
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
        if not isinstance(result, dict) or len(result) != 1 or not result.keys() <= {"task", "message"}:
            raise ValueError("Invalid A2A SendMessage response")
        if not isinstance(next(iter(result.values())), dict):
            raise ValueError("Invalid A2A response object")
        return result
