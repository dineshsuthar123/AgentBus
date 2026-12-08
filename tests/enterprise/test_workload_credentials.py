from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

pytest.importorskip("httpx")
pytest.importorskip("psycopg")
pytest.importorskip("psycopg_pool")
pytest.importorskip("jwt")

from test_control_plane import add_member, client, network_app, success, tenants

from agentbus.enterprise.app import create_app
from agentbus.enterprise.workload_credentials import create_workload_credential_router


def test_scoped_credential_rotation_and_disable_are_revocable(tenants):
    (alpha, beta), settings = tenants
    config = replace(
        settings, oidc_issuer="https://identity.example.test", oidc_audience="workload-authority",
        oidc_jwks_url="https://identity.example.test/keys",
    )
    app = create_app(config)
    if "/v1/agents/{agent_id}/credentials/{credential_id}/rotate" not in app.openapi()["paths"]:
        app.include_router(create_workload_credential_router())
    with network_app(app) as url:
        owner_token = alpha["credential"]["token"]
        with client(url, owner_token) as owner, client(url, beta["credential"]["token"]) as outsider:
            developer_token = add_member(owner, "project-developer", "developer")
            agent = success(owner.post("/v1/agents", json={
                "name": "Scoped service", "owner_id": "project-developer",
                "project": "delivery", "environment": "production",
            }), 201)
            other = success(owner.post("/v1/agents", json={
                "name": "Unrelated scoped service", "owner_id": "project-developer",
                "project": "delivery", "environment": "testing",
            }), 201)
            identity_path = f"/v1/agents/{agent['id']}/workload-identity"
            success(owner.put(identity_path, json={"subject": "fixture-workload"}))
            endpoint = f"/v1/agents/{agent['id']}/credentials"
            old = success(owner.post(endpoint, json={}), 201)
            success(owner.put("/v1/members/project-developer/resource-scope", json={
                "project": "delivery", "environment": "production",
            }))
            rotate = f"{endpoint}/{old['id']}/rotate"
            assert outsider.get(endpoint).status_code == 404
            assert outsider.post(rotate, json={}).status_code == 404
            with client(url, developer_token) as developer:
                inventory = success(developer.get(endpoint))["items"]
                assert [item["status"] for item in inventory] == ["ACTIVE"]
                assert set(inventory[0]) == {"id", "status", "created_at", "expires_at", "revoked_at"}
                assert developer.get(f"/v1/agents/{other['id']}/credentials").status_code == 404

            def replace_once(_):
                with client(url, developer_token) as scoped:
                    response = scoped.post(rotate, json={"ttl_seconds": 300})
                    return response.status_code, response.json()

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = tuple(pool.map(replace_once, range(2)))
            assert sorted(code for code, _ in results) == [201, 404]
            replacement, = (body for code, body in results if code == 201)
            with client(url, old["token"]) as retired, client(url, replacement["token"]) as current:
                assert retired.get("/v1/me").status_code == 401
                assert success(current.get("/v1/me"))["agent_id"] == agent["id"]
                for enabled in (False, True):
                    success(owner.patch(f"/v1/agents/{agent['id']}", json={"enabled": enabled}))
                    assert current.get("/v1/me").status_code == 401
                assert owner.delete(identity_path).status_code == 404
            final = success(owner.get(endpoint))["items"]
            assert {item["status"] for item in final} == {"REVOKED"}
            audit = success(owner.get("/v1/audit"))
            assert any(row["kind"] == "credential.rotated" for row in audit["items"])
