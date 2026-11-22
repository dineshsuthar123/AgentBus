"""Bounded parsing and Streamable HTTP metadata for MCP 2026-07-28."""

from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass
from typing import Any

from starlette.datastructures import Headers


VERSION = "2026-07-28"
META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
META_CLIENT = "io.modelcontextprotocol/clientInfo"
META_SERVER = "io.modelcontextprotocol/serverInfo"
ACCEPT_TYPES = ("application/json", "text/event-stream")
MAX_REQUEST_BYTES = 131072
_MAX_SAFE_INTEGER = 2**53 - 1
_HEADER_ENCODER_PREFIX = "=?base64?"
_HEADER_ENCODER_SUFFIX = "?="
NAME_FIELDS = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}
_SERVER_INFO = {META_SERVER: {"name": "Syndra Guard", "version": "1"}}
TRACE_PARENT = re.compile(r"^00-(?!0{32})[0-9a-f]{32}-(?!0{16})[0-9a-f]{16}-[0-9a-f]{2}$")


class GatewayError(Exception):
    def __init__(
        self,
        status: int,
        code: int,
        message: str,
        *,
        request_id: str | int | None = None,
        data: dict[str, Any] | None = None,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.request_id = request_id
        self.data = data
        self.retry_after = retry_after

    def message(self) -> dict[str, Any]:
        error = {"code": self.code, "message": str(self)}
        if self.data is not None:
            error["data"] = self.data
        return {"jsonrpc": "2.0", **({"id": self.request_id} if self.request_id is not None else {}), "error": error}


@dataclass(frozen=True)
class Message:
    request_id: str | int
    method: str
    name: str | None
    params: dict[str, Any]
    traceparent: str | None
    idempotency_key: str | None
    progress_token: str | int | None


def _pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in items:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _invalid_constant(value: str) -> None:
    raise ValueError("Nonfinite JSON number")


def _check_json(value: Any, depth: int = 0) -> None:
    if depth > 40:
        raise ValueError("JSON nesting limit")
    if isinstance(value, dict):
        for key, item in value.items():
            _check_json(key, depth + 1)
            _check_json(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _check_json(item, depth + 1)
    elif isinstance(value, str):
        value.encode("utf-8")
    elif type(value) is int and abs(value) > _MAX_SAFE_INTEGER:
        raise ValueError("JSON integer exceeds interoperability range")
    elif type(value) is float and not (float("-inf") < value < float("inf")):
        raise ValueError("Nonfinite JSON number")


def parse_json(data: bytes | bytearray) -> Any:
    result = json.loads(data.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_invalid_constant)
    _check_json(result)
    return result


def json_bytes(value: Any, *, sort_keys: bool = False) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=sort_keys, separators=(",", ":")).encode("utf-8")


def rpc_result(request_id: str | int, result: dict[str, Any]) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "result": {"resultType": "complete", **result, "_meta": _SERVER_INFO},
    }


def _sentinel(value: str) -> bool:
    return value.startswith(_HEADER_ENCODER_PREFIX) and value.endswith(_HEADER_ENCODER_SUFFIX)


def _header_safe(value: str) -> bool:
    return value == value.strip(" \t") and all(char == "\t" or 32 <= ord(char) <= 126 for char in value)


def encode_header(value: str) -> str:
    if _header_safe(value) and not _sentinel(value):
        return value
    return _HEADER_ENCODER_PREFIX + base64.b64encode(value.encode("utf-8")).decode("ascii") + _HEADER_ENCODER_SUFFIX


def decode_header(value: str) -> str:
    if not _header_safe(value):
        raise ValueError("Invalid header character")
    if _sentinel(value):
        encoded = value[len(_HEADER_ENCODER_PREFIX):-len(_HEADER_ENCODER_SUFFIX)]
        try:
            return base64.b64decode(encoded, validate=True).decode("utf-8")
        except (binascii.Error, UnicodeError) as error:
            raise ValueError("Invalid Base64 header") from error
    return value


def header_value(headers: Headers, key: str, *, required: bool = False) -> str | None:
    values = headers.getlist(key)
    if len(values) > 1 or (required and not values):
        raise ValueError("Missing or ambiguous header")
    return values[0] if values else None


def parse_request(body: bytes, headers: Headers) -> Message:
    try:
        document = parse_json(body)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise GatewayError(400, -32700, "Invalid UTF-8 JSON") from error
    if not isinstance(document, dict):
        raise GatewayError(400, -32600, "Expected one JSON-RPC request")
    request_id = document.get("id")
    if type(request_id) not in (str, int) or (isinstance(request_id, str) and len(request_id) > 128):
        raise GatewayError(400, -32600, "A string or integer request ID is required")
    if document.get("jsonrpc") != "2.0" or not isinstance(document.get("method"), str):
        raise GatewayError(400, -32600, "Invalid JSON-RPC request", request_id=request_id)
    method = document["method"]
    params = document.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    version = meta.get(META_VERSION) if isinstance(meta, dict) else None
    name_field = NAME_FIELDS.get(method)
    name = params.get(name_field) if name_field and isinstance(params, dict) else None
    if name_field and (not isinstance(name, str) or not name or len(name) > 300):
        raise GatewayError(400, -32602, "Missing or invalid target name", request_id=request_id)
    try:
        if header_value(headers, "mcp-method", required=True) != method:
            raise ValueError("Method mismatch")
        header_version = header_value(headers, "mcp-protocol-version", required=True)
        if version is not None and header_version != version:
            raise ValueError("Protocol version mismatch")
        if name_field:
            if decode_header(header_value(headers, "mcp-name", required=True) or "") != name:
                raise ValueError("Name mismatch")
        elif header_value(headers, "mcp-name") is not None:
            raise ValueError("Unexpected target name")
    except ValueError as error:
        raise GatewayError(400, -32020, "MCP routing header mismatch", request_id=request_id) from error
    if header_version != VERSION:
        raise GatewayError(
            400, -32022, "Unsupported protocol version", request_id=request_id,
            data={"supported": [VERSION], "requested": header_version},
        )
    if not isinstance(meta, dict) or version is None or not isinstance(meta.get(META_CAPABILITIES), dict):
        raise GatewayError(400, -32602, "Required MCP request metadata is missing", request_id=request_id)
    traceparent = meta.get("traceparent")
    if traceparent is not None and (not isinstance(traceparent, str) or not TRACE_PARENT.fullmatch(traceparent)):
        raise GatewayError(400, -32602, "Invalid MCP trace context", request_id=request_id)
    key = meta.get("com.syndra/idempotencyKey")
    if key is not None and not isinstance(key, str):
        raise GatewayError(400, -32602, "Invalid MCP idempotency metadata", request_id=request_id)
    token = meta.get("progressToken")
    if "progressToken" in meta and (type(token) not in (str, int) or (isinstance(token, str) and len(token) > 128)):
        raise GatewayError(400, -32602, "Invalid MCP progress token", request_id=request_id)
    return Message(
        request_id, method, name,
        {key: item for key, item in params.items() if key != "_meta"},
        traceparent, key, token,
    )


def mirror_value(value: Any) -> str:
    if type(value) is bool:
        return str(value).lower()
    if type(value) is int and abs(value) <= _MAX_SAFE_INTEGER:
        return str(value)
    if type(value) is float and value.is_integer() and abs(value) <= _MAX_SAFE_INTEGER:
        return str(int(value))
    if isinstance(value, str):
        return value
    raise ValueError("Invalid MCP parameter header value")


def validate_parameter_headers(
    message: Message,
    headers: Headers,
    bindings: dict[str, tuple[str, ...]],
    arguments: dict[str, Any],
) -> dict[str, str]:
    forwarded: dict[str, str] = {}
    try:
        for name, path in bindings.items():
            key = f"mcp-param-{name}"
            item: Any = arguments
            for field in path:
                item = item.get(field) if isinstance(item, dict) else None
            actual = header_value(headers, key)
            if item is None and actual is None:
                continue
            if item is None or actual is None:
                raise ValueError("Missing or unexpected MCP parameter header")
            expected = mirror_value(item)
            decoded = decode_header(actual)
            if decoded != expected:
                if type(item) not in (float, int) or not re.fullmatch(r"[+-]?[0-9]{1,16}", decoded) or int(decoded) != int(item):
                    raise ValueError("Parameter mismatch")
            forwarded[key] = encode_header(expected)
        if any(key.startswith("mcp-param-") and key[len("mcp-param-"):] not in bindings for key in headers.keys()):
            raise ValueError("Unexpected MCP parameter header")
    except ValueError as error:
        raise GatewayError(400, -32020, "MCP parameter header mismatch", request_id=message.request_id) from error
    return forwarded
