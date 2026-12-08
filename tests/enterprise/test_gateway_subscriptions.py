"""Subscriptions through the normal control plane and independent MCP clients and peers."""

from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

anyio = pytest.importorskip("anyio")

from test_control_plane import add_agent, client, network_app, psycopg, success, tenants  # noqa: F401
from test_gateway import Authority, FastAPI, Request, StreamingResponse, httpx, serve
from test_gateway_progress import _event, _frames

from psycopg.rows import dict_row

from agentbus.enterprise.billing import configure_subscription
from agentbus.enterprise.db import scoped_transaction
from agentbus.enterprise.gateway import Connector, create_gateway_router
from agentbus.enterprise.gateway import subscriptions
from agentbus.enterprise.gateway.wire import META_CAPABILITIES, META_VERSION, VERSION, json_bytes


def _connector(origin: str, tenant: str = "team", *, enabled: bool = True) -> Connector:
    return Connector(
        tenant=tenant, name="records", endpoint=origin + "/mcp", revision="one",
        allow_private=True, allow_development_http=True, allow_resource_subscriptions=enabled,
        max_inflight=1, resources=tuple(
            {"uri": f"fixture://records/{name}", "name": name} for name in ("blue", "green", "review")
        ),
    )


def _wire(*uris: str) -> tuple[dict, dict]:
    return {
        "jsonrpc": "2.0", "id": 23, "method": subscriptions.METHOD,
        "params": {
            "_meta": {META_VERSION: VERSION, META_CAPABILITIES: {}},
            "notifications": {"resourceSubscriptions": list(uris), "resourcesListChanged": True},
        },
    }, {
        "authorization": "Bearer team-agent", "accept": "application/json, text/event-stream",
        "mcp-protocol-version": VERSION, "mcp-method": subscriptions.METHOD,
    }


class SubscriptionAuthority(Authority):
    def subscription_access(self, bearer, resource, identity, target, opening):
        assert self.authorize(bearer, resource) == identity
        return target.uris


def test_gateway_subscription_rewrites_ids_filters_payload_and_requires_opt_in():
    requests = []
    peer = FastAPI()
    blue, review = "fixture://records/blue", "fixture://records/review"

    @peer.post("/mcp")
    async def open_stream(request: Request):
        body = await request.json()
        requests.append((body, "authorization" in request.headers, "mcp-name" in request.headers))
        upstream_id = body["id"]

        async def frames():
            yield _event(subscriptions._notification(
                subscriptions.ACKNOWLEDGED, upstream_id, notifications={"resourceSubscriptions": [blue]},
            ))
            yield _event(subscriptions._notification(subscriptions.RESOURCE_UPDATED, upstream_id, uri=review))
            yield _event(subscriptions._notification(subscriptions.RESOURCE_UPDATED, upstream_id, uri=blue + "/sub"))
            yield _event(subscriptions._notification(subscriptions.RESOURCE_UPDATED, "forged", uri=blue))
            yield _event(subscriptions._notification(
                subscriptions.RESOURCE_UPDATED, upstream_id, uri=blue, payload="upstream private content",
            ))
            yield _event({
                "jsonrpc": "2.0", "id": upstream_id,
                "result": {"resultType": "complete", "_meta": {subscriptions.SUBSCRIPTION_ID: upstream_id}},
            })

        return StreamingResponse(frames(), media_type="text/event-stream")

    with serve(peer) as origin, httpx.Client(trust_env=False, timeout=6) as http:
        disabled = _connector(origin, enabled=False)
        prior_profile = disabled.model_dump(mode="json", exclude={"allow_resource_subscriptions"})
        assert disabled.fingerprint == hashlib.sha256(json_bytes(prior_profile, sort_keys=True)).hexdigest()
        assert disabled.fingerprint != _connector(origin).fingerprint
        app = FastAPI()
        app.include_router(create_gateway_router(SubscriptionAuthority(), (disabled,)))
        payload, headers = _wire(blue, review, "fixture://records/unreviewed")
        with serve(app) as gateway:
            assert http.post(gateway + "/v1/mcp/records", json=payload, headers=headers).status_code == 404
        assert not requests

        app = FastAPI()
        app.include_router(create_gateway_router(SubscriptionAuthority(), (_connector(origin),)))
        with serve(app) as gateway:
            endpoint = gateway + "/v1/mcp/records"
            invalid, _ = _wire(*[blue] * 17)
            assert http.post(endpoint, json=invalid, headers=headers).json()["error"]["code"] == -32602
            assert http.post(endpoint, json=payload, headers={**headers, "mcp-name": blue}).status_code == 400
            with http.stream("POST", endpoint, json=payload, headers=headers) as response:
                assert response.status_code == 200
                first, update, final = list(_frames(response))
        assert first == subscriptions._notification(
            subscriptions.ACKNOWLEDGED, 23, notifications={"resourceSubscriptions": [blue]},
        )
        assert update == subscriptions._notification(subscriptions.RESOURCE_UPDATED, 23, uri=blue)
        assert final["id"] == 23 and final["result"]["_meta"] == {subscriptions.SUBSCRIPTION_ID: 23}
        request, has_bearer, has_name = requests[0]
        assert len(requests) == 1 and request["id"] != 23 and not has_bearer and not has_name
        assert request["params"]["notifications"] == {"resourceSubscriptions": [blue, review]}


def test_gateway_subscription_heartbeat_cutoff_and_client_close_release_slots(monkeypatch):
    monkeypatch.setattr(subscriptions, "SUBSCRIPTION_SECONDS", 0.8)
    monkeypatch.setattr(subscriptions, "_KEEPALIVE_SECONDS", 0.02)
    disconnected = threading.Event()
    blue = "fixture://records/blue"
    peer = FastAPI()

    @peer.post("/mcp")
    async def open_stream(request: Request):
        request_id = (await request.json())["id"]

        async def frames():
            try:
                yield _event(subscriptions._notification(
                    subscriptions.ACKNOWLEDGED, request_id, notifications={"resourceSubscriptions": [blue]},
                ))
                await anyio.sleep_forever()
            finally:
                disconnected.set()

        return StreamingResponse(frames(), media_type="text/event-stream")

    with serve(peer) as origin, httpx.Client(trust_env=False, timeout=4) as http:
        app = FastAPI()
        app.include_router(create_gateway_router(SubscriptionAuthority(), (_connector(origin),), max_inflight=1))
        with serve(app) as gateway:
            endpoint = gateway + "/v1/mcp/records"
            payload, headers = _wire(blue)
            with http.stream("POST", endpoint, json=payload, headers=headers) as response:
                assert response.status_code == 200
                lines = list(response.iter_lines())
            assert ": keepalive" in lines
            first, final = (json.loads(line[6:]) for line in lines if line.startswith("data: "))
            assert first["method"] == subscriptions.ACKNOWLEDGED and final["result"]["resultType"] == "complete"
            assert disconnected.wait(2)
            disconnected.clear()
            with http.stream("POST", endpoint, json=payload, headers=headers) as response:
                assert next(_frames(response))["method"] == subscriptions.ACKNOWLEDGED
            assert disconnected.wait(2)


def test_official_mcp_resource_subscriptions_use_live_policy_and_credential(tenants, tmp_path):
    mcp = pytest.importorskip("mcp")
    import httpx2
    from mcp.client.streamable_http import streamable_http_client
    from mcp.server import MCPServer
    from mcp.server.mcpserver import Context
    from mcp.shared.exceptions import MCPError
    from mcp.shared.subscriptions import ResourceUpdated

    blue, green, review = (f"fixture://records/{name}" for name in ("blue", "green", "review"))
    unseen = "fixture://records/unreviewed"
    state = {blue: "original"}
    server = MCPServer("Independent resource update peer", version="1")

    @server.resource(blue)
    def blue_record() -> str:
        return state[blue]

    async def publish(uris: list[str], ctx) -> str:
        for uri in uris:
            if uri in state:
                state[uri] = "updated"
            await ctx.notify_resource_updated(uri)
        return "published"

    publish.__annotations__["ctx"] = Context
    server.tool()(publish)
    (organization, other), defaults = tenants

    def policy(owner, *, revoke_blue: bool = False):
        rules = [
            {"name": f"Allow {operation} on {uri}", "effect": "ALLOW", "operation": operation,
             "resource": f"mcp:records:{uri}"}
            for operation in (subscriptions.METHOD, "resources/read") for uri in (blue, green, review, unseen)
        ]
        rules.append({
            "name": "Review exceptional reads", "effect": "REQUIRE_APPROVAL", "operation": "resources/read",
            "resource": f"mcp:records:{review}", "approval_stages": [{"role": "owner"}],
        })
        if revoke_blue:
            rules.append({
                "name": "Remove blue access", "effect": "DENY", "operation": "resources/read",
                "resource": f"mcp:records:{blue}",
            })
        success(owner.post("/v1/policies", json={"rules": rules}), 201)

    def connect(url, http):
        return mcp.Client(streamable_http_client(url, http_client=http), read_timeout_seconds=6)

    async def run(origin, endpoint, owner, agent, credential):
        async with (
            httpx2.AsyncClient(trust_env=False, headers={"Authorization": "Bearer " + credential["token"]}) as guarded,
            httpx2.AsyncClient(trust_env=False) as upstream,
            connect(endpoint, guarded) as guarded_mcp,
            connect(origin + "/mcp", upstream) as peer_mcp,
        ):
            assert guarded_mcp.protocol_version == VERSION
            assert guarded_mcp.server_capabilities.resources.subscribe is True
            async with guarded_mcp.listen(resources_list_changed=True, resource_subscriptions=[blue, green, review, unseen]) as feed:
                assert feed.honored.resource_subscriptions == [blue, green]
                assert feed.honored.resources_list_changed is None
                assert {str(entry.uri) for entry in (await guarded_mcp.list_resources()).resources} == {blue, green, review}
                with pytest.raises(MCPError, match="subscription concurrency limit"):
                    async with guarded_mcp.listen(resource_subscriptions=[green]):
                        pytest.fail("A second long-lived stream bypassed the connector's slot")
                await peer_mcp.call_tool("publish", {"uris": [review, unseen, blue]})
                with anyio.fail_after(4):
                    assert await anext(feed) == ResourceUpdated(blue)
                assert (await guarded_mcp.read_resource(blue)).contents[0].text == "updated"

                await anyio.to_thread.run_sync(lambda: policy(owner, revoke_blue=True))
                await peer_mcp.call_tool("publish", {"uris": [blue, green]})
                with anyio.fail_after(4):
                    assert await anext(feed) == ResourceUpdated(green)

                await anyio.to_thread.run_sync(
                    lambda: success(owner.delete(f"/v1/agents/{agent}/credentials/{credential['id']}"), 204),
                )
                await peer_mcp.call_tool("publish", {"uris": [green]})
                with anyio.fail_after(4), pytest.raises(StopAsyncIteration):
                    await anext(feed)

    with serve(server.streamable_http_app(stateless_http=True, json_response=False)) as origin:
        route = _connector(origin, organization["tenant_id"])
        path = tmp_path / "mcp.json"
        path.write_text(json.dumps([route.model_dump(mode="json")]), encoding="utf-8")
        with (
            network_app(replace(defaults, mcp_connectors=str(path))) as gateway,
            client(gateway, organization["credential"]["token"]) as owner,
            client(gateway, other["credential"]["token"]) as second,
        ):
            agent, credential = add_agent(owner, subscriptions.METHOD, "resources/read")
            _, outsider = add_agent(second, subscriptions.METHOD, "resources/read")
            policy(owner)
            endpoint = gateway + "/v1/mcp/records"
            payload, headers = _wire(blue)
            headers["authorization"] = "Bearer " + outsider["token"]
            assert httpx.post(endpoint, json=payload, headers=headers, trust_env=False).status_code == 404
            anyio.run(run, origin, endpoint, owner, agent, credential)
            subscriptions_request, reconnect = _wire(green)
            reconnect["authorization"] = "Bearer " + credential["token"]
            assert httpx.post(endpoint, json=subscriptions_request, headers=reconnect,
                              trust_env=False).status_code == 401

            evidence = success(owner.get("/v1/audit/export"))["events"]
            opened, = (item for item in evidence if item["kind"] == "mcp.subscription.dispatch_permitted")
            assert opened["details"]["resource_count"] == 2
            assert "fixture://" not in json.dumps(opened)
            fresh = success(owner.post(f"/v1/agents/{agent}/credentials", json={}), 201)
            headers["authorization"] = "Bearer " + fresh["token"]
            success(owner.put("/v1/security/lockdown", json={"enabled": True, "reason": "subscription test"}))
            assert httpx.post(endpoint, json=payload, headers=headers, trust_env=False).status_code == 423
            success(owner.put("/v1/security/lockdown", json={"enabled": False, "reason": "entitlement test"}))
            payload["params"]["notifications"]["resourceSubscriptions"] = [green]
            expired = datetime.now(timezone.utc) - timedelta(minutes=1)
            with (
                psycopg.connect(os.environ["SYNDRA_ENTERPRISE_TEST_ADMIN_DSN"], row_factory=dict_row, autocommit=True) as db,
                scoped_transaction(db, organization["tenant_id"]),
            ):
                configure_subscription(db, organization["tenant_id"], "evaluation", "trial", expired)
            assert httpx.post(endpoint, json=payload, headers=headers, trust_env=False).status_code == 423
            assert success(owner.get("/v1/billing"))["usage"]["dispatches"] == 2
