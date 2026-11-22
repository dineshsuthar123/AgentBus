"""Pinned upstream calls with request-scoped deadlines and bounded response parsing."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import anyio
import httpx
from jsonschema import Draft202012Validator

from .catalog import Connector, Prompt, Resource, Tool
from .stream import ProgressRelay
from .wire import ACCEPT_TYPES, META_CAPABILITIES, META_CLIENT, META_VERSION, VERSION, encode_header, json_bytes, parse_json


class UpstreamError(Exception):
    pass


def _content_block(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    kind = value.get("type")
    if kind == "text":
        return isinstance(value.get("text"), str)
    if kind in ("image", "audio"):
        return isinstance(value.get("data"), str) and isinstance(value.get("mimeType"), str)
    if kind == "resource_link":
        return isinstance(value.get("uri"), str) and isinstance(value.get("name"), str)
    return kind == "resource" and _resource_contents(value.get("resource"))


def _resource_contents(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get("uri"), str)
        and ((isinstance(value.get("text"), str)) != (isinstance(value.get("blob"), str)))
    )


def _validate_result(result: Any, entry: Tool | Resource | Prompt) -> dict[str, Any]:
    if not isinstance(result, dict) or result.get("resultType") != "complete":
        raise UpstreamError("Unsupported or incomplete upstream result")
    if isinstance(entry, Tool):
        blocks = result.get("content")
        if not isinstance(blocks, list) or len(blocks) > 256 or not all(map(_content_block, blocks)):
            raise UpstreamError("Invalid upstream tool contents")
        if "isError" in result and type(result["isError"]) is not bool:
            raise UpstreamError("Invalid upstream tool error flag")
        structured = result.get("structuredContent")
        if structured is not None and not isinstance(structured, dict):
            raise UpstreamError("Invalid upstream structured contents")
        if entry.output_schema is not None and not result.get("isError", False):
            if not Draft202012Validator(entry.output_schema).is_valid(structured):
                raise UpstreamError("Upstream structured contents violate the reviewed schema")
    elif isinstance(entry, Resource):
        contents = result.get("contents")
        if (
            not isinstance(contents, list)
            or len(contents) > 256
            or not all(_resource_contents(item) and item["uri"] == entry.uri for item in contents)
        ):
            raise UpstreamError("Invalid upstream resource contents")
    else:
        messages = result.get("messages")
        if not isinstance(messages, list) or len(messages) > 256 or not all(
            isinstance(item, dict)
            and item.get("role") in ("user", "assistant")
            and _content_block(item.get("content"))
            for item in messages
        ):
            raise UpstreamError("Invalid upstream prompt messages")
    # Metadata from the upstream is not authoritative at the gateway boundary.
    return {key: item for key, item in result.items() if key != "_meta"}


async def _chunks(response: httpx.Response, limit: int) -> AsyncIterator[bytes]:
    read = 0
    async for chunk in response.aiter_raw():
        read += len(chunk)
        if read > limit:
            raise UpstreamError("Upstream result exceeds the configured size limit")
        yield chunk


async def _events(chunks: AsyncIterator[bytes]) -> AsyncIterator[Any]:
    buffered = bytearray()
    lines: list[bytes] = []
    count = 0
    scan = 0
    start = 0
    async for chunk in chunks:
        buffered.extend(chunk)
        # SSE allows LF, CRLF, and lone CR as line boundaries.
        while scan < len(buffered):
            marker = buffered[scan]
            if marker not in (10, 13):
                scan += 1
                continue
            if marker == 13 and scan + 1 == len(buffered):
                break
            line = bytes(buffered[start:scan])
            scan += 2 if marker == 13 and buffered[scan + 1] == 10 else 1
            start = scan
            if not line and lines:
                count += 1
                if count > 256:
                    raise UpstreamError("Upstream stream exceeds the event limit")
                yield parse_json(b"\n".join(lines))
                lines.clear()
            elif line == b"data" or line.startswith(b"data:"):
                lines.append(line[5:].removeprefix(b" "))
        del buffered[:start]
        scan -= start
        start = 0
    if buffered == b"\r" and lines:
        yield parse_json(b"\n".join(lines))
    elif buffered or lines:
        raise UpstreamError("Upstream event stream ended mid-message")


async def _read_response(
    response: httpx.Response, *, maximum: int, request_id: str, progress: ProgressRelay | None,
) -> dict[str, Any]:
    media = response.headers.get("content-type", "").split(";", 1)[0].lower().strip()
    if response.status_code != 200 or media not in ACCEPT_TYPES:
        raise UpstreamError("Upstream refused the request or returned an invalid media type")
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise UpstreamError("Compressed upstream responses are unsupported")
    chunks = _chunks(response, maximum)
    if media == "application/json":
        body = bytearray()
        async for chunk in chunks:
            body.extend(chunk)
        return _response_envelope(parse_json(body), request_id)
    async for event in _events(chunks):
        if isinstance(event, dict) and event.get("jsonrpc") == "2.0" and "id" not in event:
            if event.get("method") == "notifications/progress":
                if progress is not None:
                    await progress.relay(event)
                continue
            if event.get("method") == "notifications/message":
                continue
        return _response_envelope(event, request_id)
    raise UpstreamError("Upstream stream closed before its final response")


def _response_envelope(document: Any, request_id: str) -> dict[str, Any]:
    if (
        not isinstance(document, dict)
        or document.get("jsonrpc") != "2.0"
        or document.get("id") != request_id
        or ("result" in document) == ("error" in document)
    ):
        raise UpstreamError("Invalid upstream JSON-RPC response envelope")
    if "result" not in document:
        raise UpstreamError("Upstream rejected the dispatched operation")
    return document


def connector_transport(concurrency: int) -> httpx.AsyncHTTPTransport:
    return httpx.AsyncHTTPTransport(
        trust_env=False, retries=0,
        limits=httpx.Limits(max_connections=concurrency, max_keepalive_connections=min(concurrency, 8), keepalive_expiry=10),
    )


async def call_upstream(
    transport: httpx.AsyncHTTPTransport,
    connector: Connector,
    entry: Tool | Resource | Prompt,
    method: str,
    name: str,
    arguments: dict[str, Any],
    mirrored: dict[str, str],
    idempotency_key: str,
    traceparent: str | None,
    progress: ProgressRelay | None = None,
) -> dict[str, Any]:
    request_id = uuid4().hex
    meta = {
        META_VERSION: VERSION,
        META_CAPABILITIES: {},
        META_CLIENT: {"name": "Syndra Guard", "version": "1"},
    }
    if traceparent:
        meta["traceparent"] = traceparent
    if progress is not None:
        meta["progressToken"] = progress.upstream_token
    params: dict[str, Any] = {"_meta": meta}
    if isinstance(entry, Resource):
        params["uri"] = name
    else:
        params.update({"name": name, "arguments": arguments})
    outbound = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
    headers = {
        "content-type": "application/json",
        "accept": ", ".join(ACCEPT_TYPES),
        "accept-encoding": "identity",
        "mcp-protocol-version": VERSION,
        "mcp-method": method,
        "mcp-name": encode_header(name),
        "idempotency-key": idempotency_key,
        **mirrored,
    }
    if traceparent:
        headers["traceparent"] = traceparent
    try:
        credential = connector.credential()
        if credential is not None:
            headers["authorization"] = "Bearer " + credential.get_secret_value()
        outgoing = httpx.Request("POST", connector.endpoint, content=json_bytes(outbound), headers=headers)
        # The transport pools sockets only. Every request has independently constructed credentials and headers.
        with anyio.fail_after(connector.timeout_seconds):
            response = await transport.handle_async_request(outgoing)
            response.request = outgoing
            try:
                document = await _read_response(
                    response, maximum=connector.max_response_bytes, request_id=request_id, progress=progress,
                )
            finally:
                with anyio.CancelScope(shield=True):
                    await response.aclose()
        return _validate_result(document["result"], entry)
    except (TimeoutError, httpx.HTTPError, RecursionError, ValueError, UnicodeError) as error:
        raise UpstreamError("Upstream exchange could not be validated") from error
