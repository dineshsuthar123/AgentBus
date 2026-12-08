"""Framework-independent client for the Syndra MCP enforcement endpoint."""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass, field
from typing import Any, Literal, TypedDict
from urllib.parse import quote, urlsplit
from uuid import uuid4

import httpx

from .telemetry import trace_context
from .gateway.wire import (
    ACCEPT_TYPES,
    META_CAPABILITIES,
    META_CLIENT,
    META_VERSION,
    VERSION,
    encode_header,
    mirror_value,
    parse_json,
)


def _validate_endpoint(url: str) -> None:
    endpoint = urlsplit(url)
    if (
        not endpoint.hostname
        or endpoint.username is not None
        or endpoint.password is not None
        or endpoint.fragment
        or endpoint.query
        or (
            endpoint.scheme != "https"
            and not (endpoint.scheme == "http" and endpoint.hostname in {"127.0.0.1", "::1"})
        )
    ):
        raise ValueError("Use an HTTPS gateway URL or an explicit loopback development URL")

class McpCallError(RuntimeError):
    def __init__(self, status: int, code: int, detail: str, action_id: str | None = None) -> None:
        super().__init__(detail)
        self.status = status
        self.code = code
        self.action_id = action_id


@dataclass(frozen=True)
class GatewayClient:
    endpoint: str
    bearer: str = field(repr=False)
    timeout_seconds: float = 45

    def __post_init__(self) -> None:
        _validate_endpoint(self.endpoint)

    def discover(self) -> dict[str, Any]:
        return self._rpc("server/discover")

    def list_tools(self) -> dict[str, Any]:
        return self._rpc("tools/list")

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        idempotency_key: str | None = None,
        mirrored_parameters: dict[str, str | bool | int] | None = None,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        return self._rpc(
            "tools/call", {"name": name, "arguments": arguments}, name=name,
            idempotency_key=idempotency_key, traceparent=traceparent,
            parameters=mirrored_parameters,
        )

    def read_resource(self, uri: str) -> dict[str, Any]:
        return self._rpc("resources/read", {"uri": uri}, name=uri)

    def get_prompt(self, name: str, arguments: dict[str, str]) -> dict[str, Any]:
        return self._rpc("prompts/get", {"name": name, "arguments": arguments}, name=name)

    def _rpc(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        *,
        name: str | None = None,
        idempotency_key: str | None = None,
        traceparent: str | None = None,
        parameters: dict[str, str | bool | int] | None = None,
    ) -> dict[str, Any]:
        request_id = uuid4().hex
        metadata: dict[str, Any] = {
            META_VERSION: VERSION,
            META_CAPABILITIES: {},
            META_CLIENT: {"name": "syndra-python", "version": "1"},
        }
        if idempotency_key is not None:
            metadata["com.syndra/idempotencyKey"] = idempotency_key
        headers = {
            "authorization": "Bearer " + self.bearer,
            "accept": ", ".join(ACCEPT_TYPES),
            "accept-encoding": "identity",
            "mcp-protocol-version": VERSION,
            "mcp-method": method,
        }
        if traceparent is None:
            trace_context.inject(headers)
            traceparent = headers.get("traceparent")
        if traceparent is not None:
            headers["traceparent"] = traceparent
            metadata["traceparent"] = traceparent
        if name is not None:
            headers["mcp-name"] = encode_header(name)
        for header, value in (parameters or {}).items():
            headers["mcp-param-" + header] = encode_header(mirror_value(value))
        body = {
            "jsonrpc": "2.0", "id": request_id, "method": method,
            "params": {**(payload or {}), "_meta": metadata},
        }
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=self.timeout_seconds) as client:
            with client.stream("POST", self.endpoint, json=body, headers=headers) as response:
                if response.headers.get("content-type", "").split(";", 1)[0] != "application/json":
                    raise McpCallError(response.status_code, -32603, "Expected a Syndra JSON response")
                if response.headers.get("content-encoding", "identity") != "identity":
                    raise McpCallError(response.status_code, -32603, "Unsupported gateway encoding")
                result = bytearray()
                for chunk in response.iter_raw():
                    result.extend(chunk)
                    if len(result) > 5_242_880:
                        raise McpCallError(response.status_code, -32603, "Gateway result exceeds the SDK size limit")
                status = response.status_code
        try:
            document = parse_json(result)
        except (ValueError, RecursionError) as error:
            raise McpCallError(status, -32603, "Malformed gateway response") from error
        if isinstance(document, dict) and document.get("jsonrpc") == "2.0":
            details = document.get("error")
            if isinstance(details, dict) and document.get("id") in (None, request_id):
                data = details.get("data")
                action_id = data.get("actionId") if isinstance(data, dict) else None
                raise McpCallError(status, int(details["code"]), str(details["message"]), action_id)
            if status == 200 and document.get("id") == request_id and isinstance(document.get("result"), dict):
                return document["result"]
        raise McpCallError(status, -32603, "Unexpected gateway response")


class RegisteredAgent(TypedDict):
    id: str
    name: str
    project: str
    environment: str
    version: str
    capabilities: list[str]


class Credential(TypedDict):
    id: str
    token: str
    expires_at: str


class WorkflowActionBinding(TypedDict):
    action_id: str
    fingerprint: str


class ControlPlaneError(RuntimeError):
    def __init__(self, status: int, detail: Any) -> None:
        super().__init__(detail if isinstance(detail, str) else "Syndra rejected the request")
        self.status = status
        self.detail = detail


def receipt_integrity(package: dict[str, Any]) -> bool:
    """Check the receipt's content digest for consistency."""
    receipt, claimed = package.get("receipt"), package.get("sha256")
    if package.get("integrity") != "content-digest-v1" or not isinstance(receipt, dict) or not isinstance(claimed, str):
        return False
    try:
        canonical = json.dumps(
            receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False,
        ).encode("ascii")
        return hmac.compare_digest(hashlib.sha256(canonical).hexdigest(), claimed)
    except (RecursionError, TypeError, ValueError):
        return False


@dataclass(frozen=True)
class ControlPlaneClient:
    """Framework-neutral control-plane operations using the caller's scoped token."""

    base_url: str
    bearer: str = field(repr=False)
    organization: str | None = None
    timeout_seconds: float = 45

    def __post_init__(self) -> None:
        _validate_endpoint(self.base_url)

    def register_agent(
        self, name: str, *, capabilities: list[str], project: str = "default",
        environment: str = "development", framework: str = "custom", provider: str = "unspecified",
        version: str = "1",
    ) -> RegisteredAgent:
        return self._request("POST", "/v1/agents", {
            "name": name, "capabilities": capabilities, "project": project,
            "environment": environment, "framework": framework, "provider": provider, "version": version,
        })

    def identity(self) -> dict[str, Any]:
        return self._request("GET", "/v1/me")

    def issue_agent_credential(self, agent_id: str, ttl_seconds: int = 3600) -> Credential:
        return self._request("POST", f"/v1/agents/{quote(agent_id, safe='')}/credentials", {
            "ttl_seconds": ttl_seconds,
        })

    def evaluate(
        self, agent_id: str, operation: str, resource: str, arguments: dict[str, Any], idempotency_key: str,
    ) -> dict[str, Any]:
        return self._action("evaluate", agent_id, operation, resource, arguments, idempotency_key)

    def submit(
        self, agent_id: str, operation: str, resource: str, arguments: dict[str, Any], idempotency_key: str,
    ) -> dict[str, Any]:
        return self._action("submit", agent_id, operation, resource, arguments, idempotency_key)

    def inspect(self, action_id: str) -> dict[str, Any]:
        return self._request("GET", self._action_path(action_id))

    def decide(
        self, action_id: str, decision: Literal["approve", "reject"], reason: str | None = None,
    ) -> dict[str, Any]:
        return self._request("POST", self._action_path(action_id, "approvals"), {
            "decision": decision, "reason": reason,
        })

    def dispatch(self, action_id: str) -> dict[str, Any]:
        return self._request("POST", self._action_path(action_id, "dispatch"))

    def report(self, action_id: str, reported: dict[str, Any], *, uncertain: bool = False) -> dict[str, Any]:
        return self._request("POST", self._action_path(action_id, "complete"), {
            "reported": reported, "uncertain": uncertain,
        })

    def execute(self, action_id: str) -> dict[str, Any]:
        """Run an action on a configured platform-owned execution channel."""
        return self._request("POST", self._action_path(action_id, "execute"))

    def read_counter(self, counter_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/counters/{quote(counter_id, safe='')}")

    def receipt(self, action_id: str) -> dict[str, Any]:
        return self._request("GET", self._action_path(action_id, "receipt"))

    def start_workflow(
        self, definition_id: str, revision: int, idempotency_key: str, attempt_budget: int,
        *, deadline_seconds: int = 3600, action_bindings: dict[str, WorkflowActionBinding] | None = None,
        model_request_bindings: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        return self._request("POST", "/v1/runtime/workflow-runs", {
            "definition_id": definition_id, "revision": revision, "idempotency_key": idempotency_key,
            "attempt_budget": attempt_budget, "deadline_seconds": deadline_seconds,
            "action_bindings": action_bindings or {},
            **({"model_request_bindings": model_request_bindings} if model_request_bindings else {}),
        })

    def inspect_workflow(self, run_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/runtime/workflow-runs/{quote(run_id, safe='')}")

    @staticmethod
    def _action_path(action_id: str, suffix: str = "") -> str:
        path = f"/v1/actions/{quote(action_id, safe='')}"
        return f"{path}/{suffix}" if suffix else path

    def _action(
        self, route: str, agent_id: str, operation: str, resource: str,
        arguments: dict[str, Any], idempotency_key: str,
    ) -> dict[str, Any]:
        return self._request("POST", f"/v1/actions/{route}", {
            "agent_id": agent_id, "operation": operation, "resource": resource,
            "arguments": arguments, "idempotency_key": idempotency_key,
        })

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        headers = {"authorization": "Bearer " + self.bearer, "accept": "application/json", "accept-encoding": "identity"}
        trace_context.inject(headers)
        if self.organization:
            headers["x-syndra-organization"] = self.organization
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=self.timeout_seconds) as http:
            with http.stream(method, self.base_url.rstrip("/") + path, json=payload, headers=headers) as response:
                status = response.status_code
                body = bytearray()
                if response.headers.get("content-encoding", "identity") != "identity":
                    raise ControlPlaneError(status, "Unsupported control-plane encoding")
                for chunk in response.iter_raw():
                    body.extend(chunk)
                    if len(body) > 5_242_880:
                        raise ControlPlaneError(status, "Control-plane result exceeds the SDK size limit")
        try:
            result = json.loads(body)
        except (ValueError, UnicodeError, RecursionError) as error:
            raise ControlPlaneError(status, "Malformed control-plane response") from error
        if not 200 <= status < 300 or not isinstance(result, dict):
            raise ControlPlaneError(status, result.get("detail") if isinstance(result, dict) else None)
        return result
