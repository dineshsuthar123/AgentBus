"""Framework-independent client for the Syndra MCP enforcement endpoint."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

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
        endpoint = urlsplit(self.endpoint)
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
        if traceparent is not None:
            metadata["traceparent"] = traceparent
        if idempotency_key is not None:
            metadata["com.syndra/idempotencyKey"] = idempotency_key
        headers = {
            "authorization": "Bearer " + self.bearer,
            "accept": ", ".join(ACCEPT_TYPES),
            "accept-encoding": "identity",
            "mcp-protocol-version": VERSION,
            "mcp-method": method,
        }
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

