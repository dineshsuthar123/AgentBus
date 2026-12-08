"""Bridge a local MCP stdio client to a reviewed Syndra HTTP connector."""

from __future__ import annotations

import os
import sys
from typing import Any, BinaryIO
from uuid import uuid4

import anyio
import httpx

from .catalog import parameter_headers
from .wire import (
    ACCEPT_TYPES, MAX_REQUEST_BYTES, META_CAPABILITIES, META_CLIENT, META_VERSION, NAME_FIELDS,
    TRACE_PARENT, VERSION, GatewayError, encode_header, json_bytes, mirror_value, parse_json,
)

LEGACY_VERSION = "2025-11-25"
MAX_RESPONSE_BYTES = 5_242_880
MAX_PENDING = 8
LEGACY_METHODS = frozenset({
    "ping", "tools/list", "tools/call", "resources/list", "resources/read", "prompts/list", "prompts/get",
})


def error(request_id, code: int, message: str, data=None) -> dict:
    return GatewayError(400, code, message, request_id=request_id, data=data).message()


class Bridge:
    def __init__(self, http: httpx.AsyncClient, endpoint: str):
        self.http = http
        self.endpoint = endpoint

    async def exchange(self, document: dict, headers: dict) -> dict:
        request_id = document["id"]
        try:
            async with self.http.stream("POST", self.endpoint, content=json_bytes(document), headers=headers) as response:
                if response.headers.get("content-type", "").split(";", 1)[0] != "application/json":
                    raise ValueError("Expected a gateway JSON-RPC response")
                if response.headers.get("content-encoding", "identity") != "identity":
                    raise ValueError("Unexpected gateway response encoding")
                body = bytearray()
                async for block in response.aiter_raw():
                    if len(body) + len(block) > MAX_RESPONSE_BYTES:
                        raise ValueError("Gateway response exceeded the local bound")
                    body.extend(block)
            envelope = parse_json(body)
            if (not isinstance(envelope, dict) or envelope.get("jsonrpc") != "2.0"
                    or ("result" in envelope) == ("error" in envelope)):
                raise ValueError("Invalid gateway response envelope")
            if envelope.get("id") == request_id:
                return envelope
            if envelope.get("id") is None and isinstance(envelope.get("error"), dict):
                return {**envelope, "id": request_id}
        except (httpx.HTTPError, ValueError, RecursionError):
            pass
        return error(request_id, -32603, "The Syndra gateway response could not be established")

    async def forward(self, document: dict) -> dict:
        request_id, method = document["id"], document["method"]
        params = document.get("params")
        meta = params.get("_meta") if isinstance(params, dict) else None
        version = meta.get(META_VERSION) if isinstance(meta, dict) else None
        if version != VERSION:
            return error(request_id, -32022, "Unsupported protocol version", {
                "supported": [VERSION], "requested": version,
            })
        if not isinstance(meta.get(META_CAPABILITIES), dict):
            return error(request_id, -32602, "Required MCP request metadata is missing")
        headers = {
            "content-type": "application/json", "accept": ", ".join(ACCEPT_TYPES), "accept-encoding": "identity",
            "mcp-method": method, "mcp-protocol-version": VERSION,
        }
        traceparent = meta.get("traceparent")
        if isinstance(traceparent, str) and TRACE_PARENT.fullmatch(traceparent):
            headers["traceparent"] = traceparent
        target = NAME_FIELDS.get(method)
        if target:
            name = params.get(target)
            if not isinstance(name, str) or not name or len(name) > 300:
                return error(request_id, -32602, "Missing or invalid MCP target name")
            headers["mcp-name"] = encode_header(name)
            if method == "tools/call":
                listed = await self.exchange({
                    "jsonrpc": "2.0", "method": "tools/list", "id": uuid4().hex,
                    "params": {"_meta": {META_VERSION: VERSION, META_CAPABILITIES: {}}},
                }, {key: value for key, value in headers.items() if key != "mcp-name"} | {"mcp-method": "tools/list"})
                if "error" in listed:
                    return {**listed, "id": request_id}
                try:
                    for tool in listed["result"]["tools"]:
                        if tool["name"] != name:
                            continue
                        for key, path in parameter_headers(tool["inputSchema"]).items():
                            value = params.get("arguments", {})
                            for component in path:
                                value = value.get(component) if isinstance(value, dict) else None
                            if value is not None:
                                headers["mcp-param-" + key] = encode_header(mirror_value(value))
                        break
                except (TypeError, ValueError, KeyError):
                    return error(request_id, -32602, "A reviewed MCP parameter could not be encoded")
        return await self.exchange(document, headers)


async def relay(bridge: Bridge, source: BinaryIO, output: BinaryIO) -> int:
    pending: dict[str | int, anyio.CancelScope] = {}
    legacy = False
    initialized = False

    def write(document: dict) -> None:
        output.write(json_bytes(document) + b"\n")
        output.flush()

    async def invoke(document: dict, scope: anyio.CancelScope, legacy_result: bool) -> None:
        with scope:
            with anyio.move_on_after(50) as deadline:
                result = await bridge.forward(document)
            if deadline.cancel_called:
                result = error(document["id"], -32603, "The Syndra gateway deadline elapsed")
            if legacy_result and isinstance(result.get("result"), dict):
                result = {**result, "result": {
                    key: value for key, value in result["result"].items() if key not in {"resultType", "_meta"}
                }}
            write(result)
        pending.pop(document["id"], None)

    async with anyio.create_task_group() as tasks:
        while line := await anyio.to_thread.run_sync(source.readline, MAX_REQUEST_BYTES + 2):
            if len(line) > MAX_REQUEST_BYTES + 1 or not line.endswith(b"\n"):
                tasks.cancel_scope.cancel()
                return 2
            try:
                document = parse_json(line)
            except (ValueError, RecursionError):
                write(error(None, -32700, "Invalid MCP JSON message"))
                continue
            if not isinstance(document, dict) or document.get("jsonrpc") != "2.0" or not isinstance(document.get("method"), str):
                write(error(None, -32600, "Expected one JSON-RPC request"))
                continue
            method = document["method"]
            params = document.get("params")
            if "id" not in document:
                if method == "notifications/initialized" and legacy:
                    initialized = True
                if method == "notifications/cancelled" and isinstance(params, dict):
                    cancelled = params.get("requestId")
                    if type(cancelled) in (int, str) and cancelled in pending:
                        pending[cancelled].cancel()
                continue
            request_id = document["id"]
            if type(request_id) not in (int, str) or (isinstance(request_id, str) and len(request_id) > 128):
                write(error(None, -32600, "Invalid MCP request ID"))
                continue
            if request_id in pending or len(pending) == MAX_PENDING:
                write(error(request_id, -32600, "Duplicate MCP request ID or local concurrency limit"))
                continue
            if method == "initialize":
                if legacy or pending or not isinstance(params, dict) or not isinstance(params.get("protocolVersion"), str):
                    write(error(request_id, -32602, "Invalid legacy MCP initialization"))
                    continue
                discover = await bridge.forward({
                    "jsonrpc": "2.0", "method": "server/discover", "id": request_id,
                    "params": {"_meta": {META_VERSION: VERSION, META_CAPABILITIES: {}}},
                })
                if "error" in discover:
                    write(discover)
                    continue
                caps = discover.get("result", {}).get("capabilities")
                if not isinstance(caps, dict):
                    write(error(request_id, -32603, "The Syndra gateway discovery response is invalid"))
                    continue
                legacy = True
                write({
                    "jsonrpc": "2.0", "id": request_id, "result": {
                        "protocolVersion": LEGACY_VERSION, "capabilities": caps,
                        "serverInfo": {"name": "Syndra Guard", "version": "1"},
                    },
                })
                continue
            if legacy:
                if not initialized or method not in LEGACY_METHODS:
                    write(error(request_id, -32601, "Legacy MCP method unavailable"))
                    continue
                if params is not None and not isinstance(params, dict):
                    write(error(request_id, -32602, "Invalid MCP request parameters"))
                    continue
                supplied = (params or {}).get("_meta", {})
                meta: dict[str, Any] = {
                    META_VERSION: VERSION, META_CAPABILITIES: {}, META_CLIENT: {"name": "syndra-stdio", "version": "1"},
                }
                if isinstance(supplied, dict):
                    meta.update({key: supplied[key] for key in ("traceparent", "com.syndra/idempotencyKey") if key in supplied})
                document = {**document, "params": {**(params or {}), "_meta": meta}}
            scope = anyio.CancelScope()
            pending[request_id] = scope
            tasks.start_soon(invoke, document, scope, legacy)
        tasks.cancel_scope.cancel()
    return 0


async def _run(endpoint: str, credential: str) -> int:
    async with httpx.AsyncClient(
        headers={"authorization": "Bearer " + credential}, timeout=45, trust_env=False, follow_redirects=False,
        limits=httpx.Limits(max_connections=MAX_PENDING, max_keepalive_connections=MAX_PENDING),
    ) as client:
        return await relay(Bridge(client, endpoint), sys.stdin.buffer, sys.stdout.buffer)


def main() -> int:
    from ..sdk import _validate_endpoint

    endpoint = os.getenv("SYNDRA_GATEWAY_URL", "")
    credential = os.getenv("SYNDRA_GATEWAY_TOKEN", "")
    try:
        _validate_endpoint(endpoint)
        if not credential or len(credential) > 8192 or any(not 33 <= ord(char) <= 126 for char in credential):
            raise ValueError("Invalid local bridge credential")
    except ValueError:
        print("Configure SYNDRA_GATEWAY_URL and a scoped SYNDRA_GATEWAY_TOKEN.", file=sys.stderr)
        return 2
    return anyio.run(_run, endpoint, credential)


if __name__ == "__main__":
    raise SystemExit(main())
