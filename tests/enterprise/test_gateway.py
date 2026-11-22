"""Networked MCP transport and enforcement-boundary tests."""

from __future__ import annotations

import json
import socket
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from uuid import uuid4

import pytest

fastapi = pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")
uvicorn = pytest.importorskip("uvicorn")
pytest.importorskip("opentelemetry")

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from agentbus.enterprise.gateway import Connector, GatewayAction, GatewayIdentity, create_gateway_router
from agentbus.enterprise.gateway.wire import META_CAPABILITIES, META_VERSION, VERSION
from agentbus.enterprise.sdk import GatewayClient, McpCallError


@contextmanager
def serve(app: object) -> Iterator[str]:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        config = uvicorn.Config(
            app, host="127.0.0.1", port=port, log_level="warning", access_log=False,
            timeout_graceful_shutdown=2,
        )
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(timeout=4)
            assert not thread.is_alive()


@dataclass
class Authority:
    """Deterministic authority contract implementation for gateway transport tests."""

    actions: dict[str, dict] = field(default_factory=dict)
    seen: list[tuple[str, str | None]] = field(default_factory=list)
    offline: bool = False
    quota_unavailable: bool = False
    quota_calls: dict[tuple[str, str], int] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def authorize(self, bearer: str, resource: str | None = None) -> GatewayIdentity:
        if bearer not in ("team-agent", "other-agent"):
            raise HTTPException(401)
        self.seen.append((bearer, resource))
        return GatewayIdentity(bearer.split("-")[0], bearer)

    def consume_request_budget(self, tenant: str, connector_name: str, limit: int) -> int:
        if self.quota_unavailable:
            raise RuntimeError("quota database unavailable")
        with self.lock:
            bucket = (tenant, connector_name)
            if self.quota_calls.get(bucket, 0) >= limit:
                return 17
            self.quota_calls[bucket] = self.quota_calls.get(bucket, 0) + 1
        return 0

    def evaluate(self, bearer: str, action: GatewayAction, resource: str | None = None) -> dict:
        self.authorize(bearer, resource)
        if self.offline:
            raise RuntimeError("authority unavailable")
        if action.resource.endswith(":denied"):
            return {"decision": "DENY"}
        if action.resource.endswith(":write"):
            return {"decision": "REQUIRE_APPROVAL"}
        return {"decision": "ALLOW"}

    def submit(self, bearer: str, action: GatewayAction, resource: str | None = None) -> dict:
        decision = self.evaluate(bearer, action, resource)["decision"]
        state = {"ALLOW": "READY", "REQUIRE_APPROVAL": "PENDING_APPROVAL", "DENY": "DENIED"}[decision]
        with self.lock:
            prior = self.actions.get(action.idempotency_key)
            if prior is not None:
                if action != prior["action"]:
                    raise HTTPException(409)
                return prior.copy()
            stored = {"state": state, "id": uuid4().hex, "action": action}
            self.actions[action.idempotency_key] = stored
            return stored.copy()

    def dispatch(self, bearer: str, action_id: str, resource: str | None = None) -> bool:
        self.authorize(bearer, resource)
        with self.lock:
            row = next(item for item in self.actions.values() if item["id"] == action_id)
            if row["state"] != "READY":
                return False
            row["state"] = "DISPATCHED"
            return True

    def complete(self, tenant: str, action_id: str, reported: dict, uncertain: bool) -> None:
        with self.lock:
            row = next(item for item in self.actions.values() if item["id"] == action_id)
            assert row["state"] == "DISPATCHED" and tenant == "team"
            row["reported"] = reported
            row["state"] = "UNCERTAIN" if uncertain else "UNVERIFIABLE"

    def approve(self, key: str) -> None:
        with self.lock:
            self.actions[key]["state"] = "READY"


def connector(url: str, **settings: object) -> Connector:
    arg_schema = {
        "type": "object",
        "properties": {"value": {"type": "string", "x-mcp-header": "Value"}},
        "additionalProperties": False,
        "required": ["value"],
    }
    output_schema = {
        "type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"],
    }
    return Connector(
        tenant="team", name="fixture", endpoint=url, allow_private=True,
        allow_development_http=True, revision="one",
        tools=(
            {"name": "echo", "revision": "1", "risk": "read_only", "input_schema": arg_schema,
             "output_schema": output_schema, "description": "Echo the reviewed input"},
            {"name": "write", "revision": "3", "risk": "consequential", "input_schema": arg_schema},
            {"name": "denied", "revision": "1", "risk": "read_only"},
            {"name": "malformed", "revision": "1", "risk": "read_only"},
            {"name": "oversized", "revision": "1", "risk": "read_only"},
        ),
        **settings,
    )


@pytest.fixture
def network(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[str, Authority, list[tuple[str, str | None]]]]:
    calls: list[tuple[str, str | None]] = []
    monkeypatch.setenv("TEST_GATEWAY_UPSTREAM_TOKEN", "fixture-upstream")
    upstream = FastAPI()

    @upstream.post("/mcp")
    async def target(request: Request):
        wire = await request.json()
        name = wire["params"]["name"]
        calls.append((name, request.headers.get("authorization")))
        if name == "malformed":
            return {"jsonrpc": "2.0", "id": "other-request", "result": {}}
        value = wire["params"].get("arguments", {}).get("value", "")
        if name == "oversized":
            value = "x" * 600000
        result = {
            "jsonrpc": "2.0", "id": wire["id"],
            "result": {
                "resultType": "complete", "content": [{"type": "text", "text": value}],
                "structuredContent": {"value": value},
                "_meta": {"upstream-private": "must not be returned"},
            },
        }
        if name == "echo":
            assert wire["params"]["_meta"][META_VERSION] == VERSION
            assert request.headers["mcp-method"] == "tools/call"

            async def events():
                yield b":heartbeat\r\n\r\n"
                yield b'data: {"jsonrpc":"2.0","method":"notifications/progress"}\r\n\r\n'
                yield b"data: " + json.dumps(result).encode() + b"\n\n"
            return StreamingResponse(events(), media_type="text/event-stream")
        return result

    authority = Authority()
    with serve(upstream) as upstream_origin:
        app = FastAPI()
        app.include_router(create_gateway_router(authority, (
            connector(upstream_origin + "/mcp", credential_env="TEST_GATEWAY_UPSTREAM_TOKEN"),
        )))
        with serve(app) as gateway_origin:
            yield gateway_origin + "/v1/mcp/fixture", authority, calls


def test_governed_reads_approval_fingerprint_replay_and_unverified_outcome(network):
    endpoint, authority, calls = network
    client = GatewayClient(endpoint, "team-agent")
    assert client.discover()["supportedVersions"] == [VERSION]
    assert [tool["name"] for tool in client.list_tools()["tools"]] == ["echo", "malformed", "oversized", "write"]
    value = "kept \u2713"
    result = client.call_tool("echo", {"value": value}, mirrored_parameters={"value": value})
    assert result["structuredContent"] == {"value": value}
    assert sorted(result["_meta"]) == ["io.modelcontextprotocol/serverInfo"]
    assert calls == [("echo", "Bearer fixture-upstream")]

    with pytest.raises(McpCallError) as denied:
        client.call_tool("denied", {})
    assert denied.value.status == 403
    assert calls == [("echo", "Bearer fixture-upstream")]

    options = {"idempotency_key": "one", "mirrored_parameters": {"value": "first"}}
    with pytest.raises(McpCallError) as pending:
        client.call_tool("write", {"value": "first"}, **options)
    assert pending.value.code == 1001 and pending.value.action_id
    authority.approve("one")
    with pytest.raises(McpCallError) as changed:
        client.call_tool("write", {"value": "changed"}, idempotency_key="one", mirrored_parameters={"value": "changed"})
    assert changed.value.status == 409
    assert len(calls) == 1
    assert client.call_tool("write", {"value": "first"}, **options)["structuredContent"] == {"value": "first"}
    with pytest.raises(McpCallError) as replay:
        client.call_tool("write", {"value": "first"}, **options)
    assert replay.value.status == 409
    assert calls[-1] == ("write", "Bearer fixture-upstream") and len(calls) == 2
    assert authority.actions["one"]["state"] == "UNVERIFIABLE"
    assert authority.actions["one"]["reported"] == {"source": "mcp", "upstream_reported_error": False}


def test_mcp_transport_rejects_bad_version_header_auth_and_size(network):
    endpoint, _, calls = network
    headers = {
        "authorization": "Bearer team-agent", "accept": "application/json, text/event-stream",
        "mcp-protocol-version": VERSION, "mcp-method": "tools/call", "mcp-name": "echo",
    }
    body = {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "write", "_meta": {META_VERSION: VERSION, META_CAPABILITIES: {}}}}
    with httpx.Client(trust_env=False) as client:
        spoofed = client.post(endpoint, headers=headers, json=body)
        assert spoofed.status_code == 400 and spoofed.json()["error"]["code"] == -32020
        older = "2025-11-25"
        body["params"]["_meta"][META_VERSION] = older
        obsolete = client.post(endpoint, headers={**headers, "mcp-name": "write", "mcp-protocol-version": older}, json=body)
        assert obsolete.status_code == 400 and obsolete.json()["error"]["data"]["supported"] == [VERSION]
        invalid = client.post(endpoint, headers={**headers, "authorization": "Bearer invalid"}, json=body)
        assert invalid.status_code == 401
        cross_tenant = client.post(endpoint, headers={**headers, "authorization": "Bearer other-agent"}, json=body)
        assert cross_tenant.status_code == 404
        wrong_origin = client.post(endpoint, headers={**headers, "origin": "https://unexpected.example"}, json=body)
        assert wrong_origin.status_code == 403
        too_big = client.post(endpoint, headers={**headers, "content-type": "application/json"}, content=b"x" * 131073)
        assert too_big.status_code == 413
        assert client.get(endpoint).status_code == 405
        assert client.delete(endpoint).status_code == 405
    assert not calls


def test_uncertain_when_upstream_crashes_or_reports_invalid_data_and_fail_closed_authority(network):
    endpoint, authority, calls = network
    client = GatewayClient(endpoint, "team-agent")
    authority.offline = True
    with pytest.raises(McpCallError) as unavailable:
        client.call_tool("malformed", {})
    assert unavailable.value.status == 503 and not calls
    authority.offline = False
    for index, tool in enumerate(("malformed", "oversized", "malformed")):
        with pytest.raises(McpCallError) as invalid:
            client.call_tool(tool, {}, idempotency_key=f"invalid-{index}")
        assert invalid.value.status == 502
        assert authority.actions[f"invalid-{index}"]["state"] == "UNCERTAIN"
    with pytest.raises(McpCallError) as circuit_open:
        client.call_tool("malformed", {}, idempotency_key="after-budget")
    assert circuit_open.value.status == 503 and len(calls) == 3
    assert "after-budget" not in authority.actions


@pytest.mark.parametrize("url", [
    "https://upstream.example/mcp", "http://8.8.8.8/mcp",
    "http://169.254.169.254/mcp", "https://[::ffff:127.0.0.1]/mcp",
    "http://name:pass@127.0.0.1/mcp", "https://127.0.0.1/mcp?token=fixture",
])
def test_upstream_destination_is_pinned_and_protected(url: str):
    with pytest.raises(ValueError):
        connector(url)


def test_oauth_metadata_and_shared_resource_audience(network):
    endpoint, _, _ = network
    authority = Authority()
    app = FastAPI()
    app.include_router(create_gateway_router(
        authority, (connector(endpoint),),
        public_base_url="https://guard.example", oauth_issuer="https://auth.example/tenant",
        max_inflight=2,
    ))
    with serve(app) as base:
        metadata = base + "/.well-known/oauth-protected-resource/v1/mcp/fixture"
        with httpx.Client(trust_env=False) as http:
            document = http.get(metadata).json()
            assert document["resource"] == "https://guard.example/v1/mcp/fixture"
            assert http.post(base + "/v1/mcp/fixture").headers["www-authenticate"] == (
                'Bearer resource_metadata="https://guard.example/.well-known/oauth-protected-resource/v1/mcp/fixture", scope="mcp"'
            )
        GatewayClient(base + "/v1/mcp/fixture", "team-agent").list_tools()
    assert authority.seen and {value for _, value in authority.seen} == {document["resource"]}


@pytest.mark.parametrize("json_response", [True, False])
def test_official_mcp_sdk_across_independent_network_peers(json_response: bool):
    mcp = pytest.importorskip("mcp")
    import anyio
    import httpx2
    from mcp.client.streamable_http import streamable_http_client
    from mcp.server import MCPServer

    upstream = MCPServer("independent official test peer", version="1")
    effects: list[str] = []

    @upstream.tool()
    def message(value: str) -> str:
        effects.append(value)
        return value

    with serve(upstream.streamable_http_app(json_response=json_response, stateless_http=True)) as upstream_url:
        authority = Authority()
        route = Connector(
            tenant="team", name="official", endpoint=upstream_url + "/mcp",
            allow_private=True, allow_development_http=True, revision="1",
            tools=({
                "name": "message", "revision": "1", "risk": "read_only",
                "input_schema": {
                    "type": "object", "properties": {"value": {"type": "string"}},
                    "required": ["value"], "additionalProperties": False,
                },
            },),
        )
        app = FastAPI()
        app.include_router(create_gateway_router(authority, (route,)))

        async def use_official_client(base: str) -> None:
            async with httpx2.AsyncClient(headers={"Authorization": "Bearer team-agent"}, trust_env=False) as session:
                transport = streamable_http_client(base + "/v1/mcp/official", http_client=session)
                async with mcp.Client(transport) as client:
                    assert client.protocol_version == VERSION
                    assert [tool.name for tool in (await client.list_tools()).tools] == ["message"]
                    result = await client.call_tool("message", {"value": "verified transport"})
                    assert result.content[0].text == "verified transport"

        with serve(app) as gateway:
            anyio.run(use_official_client, gateway)
    assert effects == ["verified transport"]


def test_upstream_connection_reuse_excludes_response_cookies():
    upstream = FastAPI()
    connections = []

    @upstream.post("/mcp")
    async def answer(request: Request):
        body = await request.json()
        connections.append((request.client.port, request.headers.get("cookie")))
        return JSONResponse(
            {
                "jsonrpc": "2.0", "id": body["id"],
                "result": {"resultType": "complete", "content": [{"type": "text", "text": "ready"}]},
            },
            headers={"Set-Cookie": "fixture=ignored; Path=/"},
        )

    with serve(upstream) as origin:
        app = FastAPI()
        app.include_router(create_gateway_router(Authority(), (
            Connector(
                tenant="team", name="pool", endpoint=origin + "/mcp", revision="1",
                allow_private=True, allow_development_http=True,
                tools=({"name": "status", "risk": "read_only", "revision": "1"},),
            ),
        )))
        with serve(app) as gateway:
            sdk = GatewayClient(gateway + "/v1/mcp/pool", "team-agent")
            assert sdk.call_tool("status", {})["content"][0]["text"] == "ready"
            assert sdk.call_tool("status", {})["content"][0]["text"] == "ready"
    assert len(connections) == 2 and connections[0][0] == connections[1][0]
    assert all(cookie is None for _, cookie in connections)


@pytest.mark.parametrize(("mode", "negotiated"), [("auto", VERSION), ("legacy", "2025-11-25")])
def test_official_mcp_stdio_negotiates_and_calls_the_guarded_gateway(network, mode, negotiated):
    mcp = pytest.importorskip("mcp")
    import anyio
    from mcp.client.stdio import StdioServerParameters

    endpoint, authority, calls = network

    async def request_tool():
        server = StdioServerParameters(
            command=sys.executable, args=["-m", "agentbus.enterprise.gateway.stdio"],
            env={"SYNDRA_GATEWAY_URL": endpoint, "SYNDRA_GATEWAY_TOKEN": "team-agent"},
        )
        async with mcp.Client(server, mode=mode, read_timeout_seconds=10) as client:
            assert client.protocol_version == negotiated
            tools = await client.list_tools()
            assert "echo" in {tool.name for tool in tools.tools}
            assert "denied" not in {tool.name for tool in tools.tools}
            result = await client.call_tool("echo", {"value": "verified stdio route"})
            assert result.content[0].text == "verified stdio route"

    anyio.run(request_tool)
    assert calls == [("echo", "Bearer fixture-upstream")]
    assert any(row["state"] == "UNVERIFIABLE" for row in authority.actions.values())


def test_quota_outage_fails_closed_without_creating_an_action(network):
    endpoint, authority, outcomes = network
    authority.quota_unavailable = True
    client = GatewayClient(endpoint, "team-agent")
    with pytest.raises(McpCallError) as unavailable:
        client.call_tool("malformed", {}, idempotency_key="quota-outage")
    assert unavailable.value.status == 503
    assert not authority.actions and not outcomes


def test_upstream_circuit_admits_only_one_recovery_probe(monkeypatch):
    from agentbus.enterprise.gateway import circuit
    from contextlib import ExitStack

    class Clock:
        now = 10.0

        def monotonic(self):
            return self.now

    clock = Clock()
    monkeypatch.setattr(circuit, "time", clock)
    breaker = circuit.UpstreamCircuit()
    with ExitStack() as outstanding:
        stale = outstanding.enter_context(breaker.admit())
        for failed_call in range(3):
            with breaker.admit() as failure:
                failure.healthy = False
        stale.healthy = True

    with pytest.raises(circuit.CircuitOpen) as opened:
        with breaker.admit():
            pytest.fail("Opened circuit admitted an attempt")
    assert opened.value.retry_after == 30

    clock.now = 40.0
    with breaker.admit():
        with pytest.raises(circuit.CircuitOpen):
            with breaker.admit():
                pytest.fail("More than one recovery attempt was admitted")
        # A request that ends before dispatch provides no evidence about the peer.

    with breaker.admit() as failed_probe:
        failed_probe.healthy = False
    with pytest.raises(circuit.CircuitOpen):
        with breaker.admit():
            pytest.fail("Failed probe closed the circuit")

    clock.now = 70.0
    with breaker.admit() as recovered:
        recovered.healthy = True
    with breaker.admit(), breaker.admit():
        pass


def test_typescript_sdk_preserves_approval_and_quota_errors_without_retry(network):
    import os
    from pathlib import Path
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js 22 is required for TypeScript SDK interoperability")
    version = subprocess.check_output([node, "--version"], timeout=5, text=True).strip()
    major, minor = map(int, version.lstrip("v").split(".")[:2])
    if (major, minor) < (22, 17):
        pytest.skip("Node.js 22.17+ is required for TypeScript SDK interoperability")

    endpoint, authority, effects = network
    authority.quota_calls["team", "fixture"] = 118
    script = Path(__file__).with_name("gateway_sdk.mts")
    subprocess.run(
        [node, "--experimental-strip-types", str(script)], check=True, timeout=15,
        env={
            **os.environ, "SYNDRA_TEST_GATEWAY_ENDPOINT": endpoint,
            "SYNDRA_TEST_GATEWAY_TOKEN": "team-agent",
        },
    )
    assert authority.actions["typescript-pending"]["state"] == "PENDING_APPROVAL"
    assert authority.actions["typescript-read"]["state"] == "UNVERIFIABLE"
    assert effects == [("echo", "Bearer fixture-upstream")]


def test_gateway_backpressure_preserves_capacity_for_real_work():
    from concurrent.futures import ThreadPoolExecutor

    import anyio

    upstream = FastAPI()
    started = threading.Event()
    unblock = threading.Event()
    effects = []

    @upstream.post("/mcp")
    async def target(request: Request):
        data = await request.json()
        effects.append(data["params"]["name"])
        started.set()
        assert await anyio.to_thread.run_sync(unblock.wait, 8)
        return {
            "jsonrpc": "2.0", "id": data["id"],
            "result": {
                "resultType": "complete", "content": [{"type": "text", "text": "done"}],
                "structuredContent": data["params"]["arguments"],
            },
        }

    authority = Authority()
    with serve(upstream) as target_url:
        app = FastAPI()
        app.include_router(create_gateway_router(authority, (
            connector(target_url + "/mcp", max_inflight=1, requests_per_minute=2),
        )))
        with serve(app) as gateway_url, ThreadPoolExecutor(max_workers=1) as tasks:
            sdk = GatewayClient(gateway_url + "/v1/mcp/fixture", "team-agent")
            key = {"idempotency_key": "accepted", "mirrored_parameters": {"Value": "test"}}
            ongoing = tasks.submit(sdk.call_tool, "echo", {"value": "test"}, **key)
            try:
                assert started.wait(5)
                with pytest.raises(McpCallError) as capacity_error:
                    sdk.call_tool("echo", {"value": "test"}, mirrored_parameters={"Value": "test"})
                assert capacity_error.value.status == 429 and capacity_error.value.code == 1004
                assert authority.quota_calls["team", "fixture"] == 1
                assert set(authority.actions) == {"accepted"}
            finally:
                unblock.set()
            assert ongoing.result(timeout=5)["content"][0]["text"] == "done"
            assert sdk.discover()["supportedVersions"] == [VERSION]
    assert effects == ["echo"]
