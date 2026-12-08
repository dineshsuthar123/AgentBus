"""Live monitored progress through independent HTTP peers."""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from dataclasses import replace

import pytest

anyio = pytest.importorskip("anyio")
from test_control_plane import tenants  # noqa: F401
from test_gateway import Authority, FastAPI, Request, StreamingResponse, httpx, serve

from agentbus.enterprise.gateway import Connector, create_gateway_router
from agentbus.enterprise.gateway import stream
from agentbus.enterprise.gateway.wire import META_CAPABILITIES, META_VERSION, VERSION

_MISSING = object()


def _request(token=_MISSING, *, tool="progress", key="live-progress"):
    meta = {META_VERSION: VERSION, META_CAPABILITIES: {}}
    if token is not _MISSING:
        meta["progressToken"] = token
    return {
        "jsonrpc": "2.0", "id": "client-request",
        "method": "tools/call", "params": {"name": tool, "arguments": {}, "_meta": meta},
    }, {
        "authorization": "Bearer team-agent", "accept": "application/json, text/event-stream",
        "mcp-protocol-version": VERSION, "mcp-method": "tools/call", "mcp-name": tool,
        "idempotency-key": key,
    }


def _connector(url, *, tenant="team", max_inflight=1, timeout=5):
    return Connector(
        tenant=tenant, name="progress", endpoint=url + "/mcp", allow_private=True, allow_development_http=True,
        revision="read-only", timeout_seconds=timeout, max_inflight=max_inflight,
        tools=(
            {"name": "progress", "risk": "read_only", "revision": "1"},
            {"name": "write", "risk": "consequential", "revision": "1"},
        ),
    )


def _frames(response):
    for line in response.iter_lines():
        if line.startswith("data: "):
            yield json.loads(line.removeprefix("data: "))


def _event(item):
    return b"data: " + json.dumps(item).encode() + b"\n\n"


def _progress(token, progress, **extra):
    return {
        "jsonrpc": "2.0", "method": "notifications/progress",
        "params": {"progressToken": token, "progress": progress, **extra},
    }


def _result(request_id):
    return {
        "jsonrpc": "2.0", "id": request_id,
        "result": {"resultType": "complete", "content": [{"type": "text", "text": "finished"}]},
    }


@contextmanager
def _with_gateway(upstream, authority):
    with serve(upstream) as origin:
        app = FastAPI()
        app.include_router(create_gateway_router(authority, (_connector(origin),)))
        with serve(app) as gateway:
            yield gateway + "/v1/mcp/progress"


def test_live_progress_exact_tokens_redaction_and_preserved_admission():
    app = FastAPI()
    permit_result = threading.Event()
    received = []
    authority = Authority()

    @app.post("/mcp")
    async def tool(request: Request):
        body = await request.json()
        token = body["params"]["_meta"].get("progressToken")
        received.append(token)

        async def updates():
            yield _event(_progress("another-call", 50, message="ignored"))
            yield _event(_progress(token, True))
            yield _event(_progress(token, 1, total=3, message="private upstream progress text"))
            yield _event(_progress(token, 1, total=3))
            yield _event(_progress(token, 2, total=3, internal={"not": "visible"}))
            assert await anyio.to_thread.run_sync(permit_result.wait, 4)
            yield _event(_result(body["id"]))

        return StreamingResponse(updates(), media_type="text/event-stream")

    with _with_gateway(app, authority) as endpoint, httpx.Client(trust_env=False, timeout=6) as http:
        invalid, invalid_headers = _request(True, key="bad-token")
        assert http.post(endpoint, json=invalid, headers=invalid_headers).json()["error"]["code"] == -32602
        pending, pending_headers = _request("policy-review", tool="write", key="pending")
        rejected = http.post(endpoint, json=pending, headers=pending_headers)
        assert rejected.status_code == 403 and rejected.headers["content-type"] == "application/json"
        assert rejected.json()["error"]["code"] == 1001
        incompatible, incompatible_headers = _request("quality-zero", key="quality")
        incompatible_headers["accept"] = "application/json, text/event-stream;q=0"
        assert http.post(endpoint, json=incompatible, headers=incompatible_headers).status_code == 406
        assert not received

        wire, headers = _request(2607)
        with http.stream("POST", endpoint, json=wire, headers=headers) as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            assert response.headers["x-accel-buffering"] == "no"
            frames = _frames(response)
            assert next(frames) == _progress(2607, 1, total=3)
            assert next(frames) == _progress(2607, 2, total=3)
            assert authority.actions["live-progress"]["state"] == "DISPATCHED"
            assert len(received) == 1 and isinstance(received[0], str) and received[0] != "2607"
            blocked, blocked_headers = _request(key="capacity")
            busy = http.post(endpoint, json=blocked, headers=blocked_headers)
            assert busy.status_code == 429 and "capacity" not in authority.actions
            permit_result.set()
            final, = list(frames)
            assert final["id"] == "client-request" and final["result"]["content"] == _result("ignored")["result"]["content"]
        assert authority.actions["live-progress"]["state"] == "UNVERIFIABLE"

        json_wire, json_headers = _request(key="no-opt-in")
        ordinary = http.post(endpoint, json=json_wire, headers=json_headers)
        assert ordinary.status_code == 200 and ordinary.headers["content-type"] == "application/json"
        assert ordinary.json()["result"]["content"][0]["text"] == "finished"
        assert received[-1] is None


def test_disconnect_closes_upstream_and_persists_uncertainty(tenants, tmp_path):
    from test_control_plane import add_agent, client, network_app, success

    (organization, _), defaults = tenants
    app = FastAPI()
    stopped = threading.Event()
    peer_calls = []

    @app.post("/mcp")
    async def upstream(request: Request):
        body = await request.json()
        peer_calls.append(body["id"])
        token = body["params"]["_meta"]["progressToken"]

        async def keep_running():
            try:
                yield _event(_progress(token, 1, total=10))
                await anyio.sleep_forever()
            finally:
                stopped.set()

        return StreamingResponse(keep_running(), media_type="text/event-stream")

    with serve(app) as origin:
        path = tmp_path / "mcp.json"
        catalog = _connector(origin, tenant=organization["tenant_id"])
        path.write_text(json.dumps([catalog.model_dump(mode="json")]), encoding="utf-8")
        settings = replace(defaults, mcp_connectors=str(path))
        with network_app(settings) as backend, client(backend, organization["credential"]["token"]) as owner:
            _, credential = add_agent(owner, "tools/call")
            success(owner.post("/v1/policies", json={"rules": [{
                "name": "Permit reviewed test read", "effect": "ALLOW", "operation": "tools/call",
            }]}), 201)
            wire, headers = _request("close-now", key="disconnect")
            headers["authorization"] = "Bearer " + credential["token"]
            with httpx.Client(base_url=backend, trust_env=False, timeout=7) as http:
                with http.stream("POST", "/v1/mcp/progress", json=wire, headers=headers) as response:
                    assert next(_frames(response)) == _progress("close-now", 1, total=10)
                assert stopped.wait(4)
                deadline = time.monotonic() + 4
                while time.monotonic() < deadline:
                    action, = success(owner.get("/v1/actions"))["items"]
                    if action["verification_state"] == "UNCERTAIN":
                        break
                    time.sleep(0.03)
                else:
                    pytest.fail("Post-dispatch cancellation did not persist UNCERTAIN")
                receipt = success(owner.get(f"/v1/actions/{action['id']}/receipt"))["receipt"]
                assert receipt["verification_state"] == "UNCERTAIN"
                assert http.post("/v1/mcp/progress", json=wire, headers=headers).status_code == 409
            assert len(peer_calls) == 1


def test_slow_downstream_writes_abort_the_response_and_release_admission(monkeypatch):
    monkeypatch.setattr(stream, "_WRITE_DEADLINE_SECONDS", 0.02)
    released = []

    async def run():
        async def execute(relay):
            await relay.relay(_progress(relay.upstream_token, 1))
            pytest.fail("Stalled write did not end the exchange")

        async def receive():
            pytest.fail("Unexpected downstream receive")

        async def stalled_send(message):
            if message["type"] == "http.response.body":
                await anyio.sleep_forever()

        response = stream.ProgressResponse("request", "report", execute, pytest.fail, lambda: released.append(True))
        with anyio.fail_after(1):
            await response({"type": "http"}, receive, stalled_send)

    anyio.run(run)
    assert released == [True]


def test_official_mcp_client_and_server_exchange_live_progress():
    mcp = pytest.importorskip("mcp")
    import httpx2
    from mcp.client.streamable_http import streamable_http_client
    from mcp.server import MCPServer
    from mcp.server.mcpserver import Context

    got_first = threading.Event()
    updates = []
    authority = Authority()
    server = MCPServer("Independent MCP progress peer", version="1")

    async def progress(ctx) -> str:
        await ctx.report_progress(1, 2, "Upstream private progress text")
        assert await anyio.to_thread.run_sync(got_first.wait, 3)
        await ctx.report_progress(2, 2)
        return "independent peer done"

    progress.__annotations__["ctx"] = Context
    server.tool()(progress)

    async def run(endpoint):
        async def record(progress, total, message):
            updates.append((progress, total, message))
            got_first.set()

        async with httpx2.AsyncClient(headers={"Authorization": "Bearer team-agent"}, trust_env=False) as http:
            transport = streamable_http_client(endpoint, http_client=http)
            async with mcp.Client(transport, read_timeout_seconds=6) as client:
                assert client.protocol_version == VERSION
                assert [entry.name for entry in (await client.list_tools()).tools] == ["progress", "write"]
                result = await client.call_tool("progress", {}, progress_callback=record)
                assert result.content[0].text == "independent peer done"

    with _with_gateway(server.streamable_http_app(stateless_http=True, json_response=False), authority) as gateway:
        anyio.run(run, gateway)
    assert updates == [(1, 2, None), (2, 2, None)]


def test_progress_frame_cap_and_terminal_upstream_error():
    app = FastAPI()
    authority = Authority()

    @app.post("/mcp")
    async def tool(request: Request):
        body = await request.json()
        token = body["params"]["_meta"]["progressToken"]

        async def flood():
            for i in range(80):
                yield _event(_progress(token, i))
            await anyio.sleep_forever()

        return StreamingResponse(flood(), media_type="text/event-stream")

    with serve(app) as origin:
        gateway = FastAPI()
        gateway.include_router(create_gateway_router(authority, (_connector(origin, timeout=0.7),)))
        with serve(gateway) as base, httpx.Client(trust_env=False, timeout=5) as http:
            body, headers = _request("cap", key="interrupted")
            with http.stream("POST", base + "/v1/mcp/progress", json=body, headers=headers) as response:
                assert response.status_code == 200
                frames = list(_frames(response))
    assert len(frames) == 65
    assert [item["params"]["progress"] for item in frames[:-1]] == list(range(64))
    assert frames[-1]["id"] == "client-request"
    assert frames[-1]["error"]["code"] == 1006
    assert authority.actions["interrupted"]["state"] == "UNCERTAIN"
