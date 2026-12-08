"""Verify gateway request accounting across independent API replicas and tenants."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
import threading
import time

import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
from fastapi import FastAPI, Request

from test_control_plane import add_agent, client, network_app, success, tenants  # noqa: F401

from agentbus.enterprise.db import scoped_transaction
from agentbus.enterprise.gateway.wire import META_CAPABILITIES, META_VERSION, VERSION
from agentbus.enterprise.sdk import GatewayClient, McpCallError


def _catalog(tenant, name, endpoint, limit):
    return {
        "tenant": tenant,
        "name": name,
        "endpoint": endpoint,
        "revision": "1",
        "allow_private": True,
        "allow_development_http": True,
        "requests_per_minute": limit,
        "tools": [{"name": "read", "risk": "read_only", "revision": "1"}],
    }


def _wire(client, route, index):
    return client.post(
        f"/v1/mcp/{route}",
        headers={
            "accept": "application/json, text/event-stream",
            "mcp-protocol-version": VERSION,
            "mcp-method": "tools/call",
            "mcp-name": "read",
            "idempotency-key": f"scaling-{route}-{index}",
        },
        json={
            "jsonrpc": "2.0", "id": index, "method": "tools/call",
            "params": {"name": "read", "_meta": {META_VERSION: VERSION, META_CAPABILITIES: {}}},
        },
    )


def test_shared_quota_survives_restart_and_partitions_by_tenant_and_connector(tenants, tmp_path):
    (alpha, beta), defaults = tenants
    admin_dsn = os.environ["SYNDRA_ENTERPRISE_TEST_ADMIN_DSN"]
    alpha_id, beta_id = alpha["tenant_id"], beta["tenant_id"]
    upstream = FastAPI()
    effects = []
    effect_lock = threading.Lock()

    @upstream.post("/{target}")
    async def read(target: str, request: Request):
        body = await request.json()
        with effect_lock:
            effects.append(target)
        return {
            "jsonrpc": "2.0", "id": body["id"],
            "result": {"resultType": "complete", "content": [{"type": "text", "text": target}]},
        }

    with network_app(upstream) as target:
        path = tmp_path / "connectors.json"
        path.write_text(json.dumps([
            _catalog(alpha_id, "shared", target + "/alpha", 4),
            _catalog(beta_id, "shared", target + "/beta", 4),
            _catalog(alpha_id, "secondary", target + "/secondary", 4),
        ]), encoding="utf-8")
        settings = replace(defaults, mcp_connectors=str(path))
        tokens = []
        with network_app(settings) as primary, network_app(settings) as replica:
            for tenant in (alpha, beta):
                with client(primary, tenant["credential"]["token"]) as owner:
                    _, credential = add_agent(owner, "tools/call")
                    tokens.append(credential["token"])
                    success(owner.post("/v1/policies", json={"rules": [{
                        "name": "Allow fixture read", "operation": "tools/call", "effect": "ALLOW",
                    }]}), 201)

            # Keep the concurrency and restart phases inside one real database
            # minute, including when the test starts just before a rollover.
            with psycopg.connect(defaults.dsn) as database:
                seconds = float(database.execute("SELECT EXTRACT(SECOND FROM clock_timestamp())").fetchone()[0])
            if seconds >= 48:
                time.sleep(60 - seconds)

            with (
                client(primary, tokens[0]) as agent_primary,
                client(replica, tokens[0]) as agent_replica,
                ThreadPoolExecutor(max_workers=16) as workers,
            ):
                peers = (agent_primary, agent_replica)
                results = list(workers.map(lambda i: _wire(peers[i % 2], "shared", i), range(16)))
                assert [item.status_code for item in results].count(200) == 4
                limited = [item for item in results if item.status_code == 429]
                assert len(limited) == 12
                assert all(1 <= int(item.headers["retry-after"]) <= 60 for item in limited)
                assert all(item.json()["error"]["code"] == 1004 for item in limited)
            assert effects == ["alpha"] * 4

        with network_app(settings) as restarted:
            limited_sdk = GatewayClient(restarted + "/v1/mcp/shared", tokens[0])
            with pytest.raises(McpCallError) as quota_error:
                limited_sdk.call_tool("read", {}, idempotency_key="after-restart")
            assert quota_error.value.code == 1004 and quota_error.value.status == 429
            other_tenant = GatewayClient(restarted + "/v1/mcp/shared", tokens[1])
            other_connector = GatewayClient(restarted + "/v1/mcp/secondary", tokens[0])
            assert other_tenant.call_tool("read", {})["content"][0]["text"] == "beta"
            assert other_connector.call_tool("read", {})["content"][0]["text"] == "secondary"
            assert effects == ["alpha"] * 4 + ["beta", "secondary"]

            with psycopg.connect(defaults.dsn, autocommit=True) as service:
                assert service.execute("SELECT count(*) FROM syndra_enterprise.gateway_request_windows").fetchone() == (0,)
                with scoped_transaction(service, alpha_id):
                    assert service.execute(
                        "SELECT connector_name, request_count FROM gateway_request_windows ORDER BY connector_name"
                    ).fetchall() == [("secondary", 1), ("shared", 4)]
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    with scoped_transaction(service, alpha_id):
                        service.execute("SELECT account_gateway_request(%s, 'shared', 4)", (beta_id,))

            # Represent an expired durable bucket without waiting one minute.
            # The application must create the next window using database time.
            with psycopg.connect(admin_dsn) as admin:
                admin.execute(
                    """
                    UPDATE syndra_enterprise.gateway_request_windows
                    SET window_minute = floor(EXTRACT(EPOCH FROM clock_timestamp()) / 60) - 1
                    WHERE tenant_id = %s AND connector_name = 'shared'
                    """,
                    (alpha_id,),
                )
            assert limited_sdk.call_tool("read", {})["content"][0]["text"] == "alpha"
            with psycopg.connect(defaults.dsn, autocommit=True) as service:
                with scoped_transaction(service, alpha_id):
                    assert service.execute(
                        "SELECT request_count FROM gateway_request_windows WHERE connector_name = 'shared'"
                    ).fetchone() == (1,)


def test_quota_uses_stricter_limit_until_window_rolls(tenants):
    (alpha, _), settings = tenants
    with psycopg.connect(settings.dsn, autocommit=True) as service, scoped_transaction(service, alpha["tenant_id"]):
        admission = "SELECT account_gateway_request(%s, 'rolling', %s)"
        assert service.execute(admission, (alpha["tenant_id"], 10)).fetchone() == (0,)
        assert service.execute(admission, (alpha["tenant_id"], 10)).fetchone() == (0,)
        assert service.execute(admission, (alpha["tenant_id"], 3)).fetchone() == (0,)
        assert 1 <= service.execute(admission, (alpha["tenant_id"], 10)).fetchone()[0] <= 60
        assert service.execute(
            "SELECT request_count, request_limit FROM gateway_request_windows"
        ).fetchone() == (3, 3)
