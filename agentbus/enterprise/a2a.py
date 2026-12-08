"""A tenant-governed client for a configured A2A 1.0 JSON-RPC peer."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, AsyncExitStack, aclosing, asynccontextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from time import monotonic
from typing import Any

import anyio
import httpx

from .a2a_stream import TASK_ID, TASK_STATES, StreamObservation
from .gateway.upstream import UpstreamError
from .gateway.wire import json_bytes, parse_json
from .sdk import ControlPlaneClient, ControlPlaneError, _validate_endpoint
from .telemetry import trace_context

OPERATION = "a2a.message.send"
STREAM_OPERATION = "a2a.message.stream"
SUBSCRIBE_OPERATION = "a2a.task.subscribe"
GET_TASK_OPERATION = "a2a.task.get"
CANCEL_TASK_OPERATION = "a2a.task.cancel"
WIRE_VERSION = "1.0"
MAX_MESSAGE = 32 * 1024
MAX_RESPONSE = 512 * 1024
STREAM_SECONDS = 15
_PEER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
_DELEGATABLE = frozenset({OPERATION, STREAM_OPERATION, SUBSCRIBE_OPERATION, GET_TASK_OPERATION, CANCEL_TASK_OPERATION})
_STREAM_FAILURES = (httpx.HTTPError, UpstreamError, ValueError, RecursionError, TimeoutError)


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
class A2AStream:
    action_id: str
    events: AsyncIterator[dict[str, Any]] = field(repr=False)


def _check_credential(credential: str) -> None:
    if not isinstance(credential, str) or not 1 <= len(credential) <= 8192 or any(
        not 33 <= ord(char) <= 126 for char in credential
    ):
        raise ValueError("Invalid A2A peer credential")


@dataclass(frozen=True)
class A2ADelegation:
    tenant_id: str
    agent_id: str
    peer: str
    endpoint: str
    revision: str
    operations: frozenset[str]
    bearer: str = field(repr=False)
    remote_tenant: str | None = None

    def __post_init__(self) -> None:
        _validate_endpoint(self.endpoint)
        _check_credential(self.bearer)
        if (not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", self.tenant_id)
                or not TASK_ID.fullmatch(self.agent_id) or not _PEER.fullmatch(self.peer)
                or not _PEER.fullmatch(self.revision)):
            raise ValueError("Invalid A2A delegation binding")
        if not isinstance(self.operations, frozenset) or not self.operations or not self.operations <= _DELEGATABLE:
            raise ValueError("An A2A delegation requires reviewed operations")
        if self.remote_tenant is not None and not TASK_ID.fullmatch(self.remote_tenant):
            raise ValueError("Invalid remote A2A tenant")

    def scope_digest(self) -> str:
        return sha256(json_bytes({
            "tenant_id": self.tenant_id, "agent_id": self.agent_id, "peer": self.peer,
            "endpoint": self.endpoint, "revision": self.revision, "operations": sorted(self.operations),
            "remote_tenant": self.remote_tenant,
        }, sort_keys=True)).hexdigest()


@dataclass(frozen=True)
class GovernedA2AClient:
    control: ControlPlaneClient = field(repr=False)
    agent_id: str
    peer: str
    endpoint: str
    peer_credential: str | None = field(default=None, repr=False)
    delegation: A2ADelegation | None = None

    def __post_init__(self) -> None:
        _validate_endpoint(self.endpoint)
        if not _PEER.fullmatch(self.peer):
            raise ValueError("Use a reviewed A2A peer identifier")
        if self.peer_credential is not None:
            _check_credential(self.peer_credential)
        if self.delegation is not None and (
            self.peer_credential is not None or self.delegation.bearer == self.control.bearer
            or (self.agent_id, self.peer, self.endpoint)
            != (self.delegation.agent_id, self.delegation.peer, self.delegation.endpoint)
        ):
            raise ValueError("A2A delegation must match the configured peer and use a distinct credential")

    @staticmethod
    def _message_intent(text: str) -> dict[str, str]:
        encoded = text.encode("utf-8")
        if not 1 <= len(encoded) <= MAX_MESSAGE:
            raise ValueError("A2A message must contain 1 to 32768 UTF-8 bytes")
        return {"message_sha256": sha256(encoded).hexdigest()}

    def send_message(self, text: str, *, idempotency_key: str) -> A2AReply:
        return self._governed_call(
            "SendMessage", OPERATION, f"a2a:{self.peer}", self._message_intent(text),
            idempotency_key, {"text": text},
        )

    def stream_message(self, text: str, *, idempotency_key: str) -> AbstractAsyncContextManager[A2AStream]:
        return self._governed_stream(
            "SendStreamingMessage", STREAM_OPERATION, f"a2a:{self.peer}", self._message_intent(text),
            idempotency_key, {"text": text},
        )

    def subscribe_task(self, task_id: str, *, idempotency_key: str) -> AbstractAsyncContextManager[A2AStream]:
        if not TASK_ID.fullmatch(task_id):
            raise ValueError("Invalid A2A task identifier")
        return self._governed_stream(
            "SubscribeToTask", SUBSCRIBE_OPERATION, f"a2a:{self.peer}:task:{task_id}",
            {"task_id": task_id}, idempotency_key, {"id": task_id},
        )

    def get_task(self, task_id: str, *, idempotency_key: str) -> A2AReply:
        """Read one remote task after acquiring an explicit action permit."""
        return self._task_call("GetTask", GET_TASK_OPERATION, task_id, idempotency_key)

    def cancel_task(self, task_id: str, *, idempotency_key: str) -> A2AReply:
        """Request cancellation through its separately authorized policy operation."""
        return self._task_call("CancelTask", CANCEL_TASK_OPERATION, task_id, idempotency_key)

    def _task_call(self, method: str, operation: str, task_id: str, key: str) -> A2AReply:
        if not TASK_ID.fullmatch(task_id):
            raise ValueError("Invalid A2A task identifier")
        params: dict[str, str | int] = {"id": task_id}
        if method == "GetTask":
            params["historyLength"] = 0
        return self._governed_call(
            method, operation, f"a2a:{self.peer}:task:{task_id}", {"task_id": task_id}, key, params,
        )

    def _dispatch_action(self, operation: str, resource: str, intent: dict, key: str) -> str:
        arguments = {
            "protocol_version": WIRE_VERSION,
            "peer_endpoint_sha256": sha256(self.endpoint.encode("utf-8")).hexdigest(),
            **intent,
        }
        if self.delegation is not None:
            if operation not in self.delegation.operations:
                raise ValueError("Operation is outside the reviewed A2A delegation")
            actor = self.control.identity()
            if ((actor.get("tenant_id"), actor.get("agent_id"), actor.get("role"))
                    != (self.delegation.tenant_id, self.agent_id, "service_agent")):
                raise ValueError("The current workload does not match the A2A delegation")
            arguments["delegation_scope_sha256"] = self.delegation.scope_digest()
        action = self.control.submit(self.agent_id, operation, resource, arguments, key)
        action_id = action["id"]
        if action["state"] != "READY":
            raise A2ASendError(action_id, action["state"])
        try:
            permit = self.control.dispatch(action_id)
        except httpx.HTTPError:
            # The peer must not receive the operation until the permit is confirmed.
            raise A2ASendError(action_id, "DISPATCH_PERMIT_UNCONFIRMED") from None
        if permit.get("id") != action_id or permit.get("state") != "DISPATCHED":
            raise A2ASendError(action_id, "DISPATCH_PERMIT_UNCONFIRMED")
        return action_id

    def _request_params(self, method: str, params: dict, action_id: str) -> dict:
        if method in ("SendMessage", "SendStreamingMessage"):
            params = {"message": {
                "role": "ROLE_USER", "messageId": action_id, "parts": [{"text": params["text"]}],
            }}
        if self.delegation is not None and self.delegation.remote_tenant is not None:
            return {**params, "tenant": self.delegation.remote_tenant}
        return params

    def _governed_call(
        self, method: str, operation: str, resource: str, intent: dict, key: str, params: dict,
    ) -> A2AReply:
        action_id = self._dispatch_action(operation, resource, intent, key)
        params = self._request_params(method, params, action_id)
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

    @asynccontextmanager
    async def _governed_stream(
        self, method: str, operation: str, resource: str, intent: dict, key: str, params: dict,
    ) -> AsyncIterator[A2AStream]:
        if self.delegation is None:
            raise ValueError("A reviewed A2A delegation is required for streaming")
        action_id = await anyio.to_thread.run_sync(self._dispatch_action, operation, resource, intent, key)
        observation = StreamObservation(params.get("id"))
        deadline = anyio.current_time() + STREAM_SECONDS
        document = {"jsonrpc": "2.0", "id": action_id, "method": method,
                    "params": self._request_params(method, params, action_id)}
        exchange = AsyncExitStack()
        failure: BaseException | None = None
        try:
            try:
                with anyio.fail_after(max(0, deadline - anyio.current_time())):
                    http = await exchange.enter_async_context(
                        httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=5),
                    )
                    response = await exchange.enter_async_context(http.stream(
                        "POST", self.endpoint, headers=self._headers("text/event-stream"), json=document,
                    ))
                if response.status_code != 200 or self._response_media(response) != "text/event-stream":
                    raise ValueError("Unsupported A2A stream response")
            except _STREAM_FAILURES:
                raise A2ASendError(action_id, "UNCERTAIN") from None
            events = await exchange.enter_async_context(aclosing(self._read_stream(response, observation, action_id, deadline)))
            yield A2AStream(action_id, events)
        except BaseException as error:
            failure = error
            raise
        finally:
            with anyio.CancelScope(shield=True):
                try:
                    await exchange.aclose()
                finally:
                    report = {
                        "source": "a2a.jsonrpc.sse", "response": observation.closing if observation.complete else "unknown",
                        "event_count": observation.events, "response_sha256": observation.digest.hexdigest(),
                    }
                    try:
                        await anyio.to_thread.run_sync(
                            lambda: self._record(action_id, report, uncertain=not observation.complete),
                        )
                    except A2ASendError:
                        if failure is None or isinstance(failure, A2ASendError):
                            raise

    @staticmethod
    async def _read_stream(
        response: httpx.Response, observation: StreamObservation, action_id: str, deadline: float,
    ) -> AsyncIterator[dict]:
        try:
            async with aclosing(observation.read(response, action_id, deadline, MAX_RESPONSE)) as events:
                async for event in events:
                    yield event
        except _STREAM_FAILURES:
            raise A2ASendError(action_id, "UNCERTAIN") from None

    def _headers(self, accept: str) -> dict[str, str]:
        headers = {"a2a-version": WIRE_VERSION, "accept": accept, "accept-encoding": "identity"}
        bearer = self.delegation.bearer if self.delegation is not None else self.peer_credential
        if bearer is not None:
            headers["authorization"] = "Bearer " + bearer
        trace_context.inject(headers)
        return headers

    @staticmethod
    def _response_media(response: httpx.Response) -> str:
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            raise ValueError("Unsupported A2A response encoding")
        return response.headers.get("content-type", "").split(";", 1)[0].lower().strip()

    def _send(self, method: str, params: dict, request_id: str) -> dict:
        headers = self._headers("application/json, application/a2a+json")
        document = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        deadline = monotonic() + 10
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=5) as http:
            with http.stream("POST", self.endpoint, headers=headers, json=document) as response:
                response.raise_for_status()
                if self._response_media(response) not in {"application/json", "application/a2a+json"}:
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
                or status["state"] not in TASK_STATES
            ):
                raise ValueError("Invalid or mismatched A2A task response")
            return {"task": result}
        if not isinstance(result, dict) or len(result) != 1 or not result.keys() <= {"task", "message"}:
            raise ValueError("Invalid A2A SendMessage response")
        if not isinstance(next(iter(result.values())), dict):
            raise ValueError("Invalid A2A response object")
        return result
