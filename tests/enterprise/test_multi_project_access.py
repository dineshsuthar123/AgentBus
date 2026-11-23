"""Exercise inherited project grants through the HTTP and restricted PostgreSQL entry points."""

import secrets
from dataclasses import replace

import httpx
import psycopg
import pytest
from fastapi import HTTPException

from test_control_plane import action, add_member, client, network_app, success, tenants  # noqa: F401
from test_scim import _group, _patch, _user

from agentbus.enterprise.app import create_app
from agentbus.enterprise.auth import token_digest, validate_current
from agentbus.enterprise.db import scoped_transaction
from agentbus.enterprise.scopes import bind_resource_scope


BLUE = {"project": "blue", "environment": None}
GREEN = {"project": "green", "environment": "staging"}


def _scopes(member):
    return f"/v1/members/{member}/resource-scopes"


def test_union_keeps_exact_environment_pairs_and_revalidates_live_approval(tenants):
    (alpha, beta), settings = tenants
    app = create_app(settings)
    with network_app(app) as url:
        with client(url, alpha["credential"]["token"]) as owner, client(url, beta["credential"]["token"]) as outsider:
            reviewer_token = add_member(owner, "reviewer", "approver")
            developer_token = add_member(owner, "workload-owner", "developer")
            for member in ("reviewer", "workload-owner"):
                path = _scopes(member)
                assert owner.put(path, json={"scopes": []}).status_code == 422
                assert outsider.put(path, json={"scopes": [BLUE, GREEN]}).status_code == 404
                assert success(owner.put(path, json={"scopes": [
                    GREEN, {"project": "blue", "environment": "production"}, BLUE, GREEN,
                ]})) == {"scopes": [BLUE, GREEN]}
            rows = success(owner.get("/v1/members/resource-scopes"))["items"]
            assert {row["principal_id"] for row in rows} == {"reviewer", "workload-owner"}
            assert all(row["project"] == "blue" and row["scopes"] == [BLUE, GREEN] for row in rows)
            assert success(outsider.get("/v1/members/resource-scopes"))["items"] == []

            success(owner.post("/v1/policies", json={"rules": [{
                "name": "Require reviewer", "effect": "REQUIRE_APPROVAL", "operation": "external.update",
                "approval_stages": [{"role": "approver"}],
            }]}), 201)
            agents = {}
            for project, environment in (("blue", "staging"), ("blue", "production"), ("green", "staging"), ("green", "production"), ("red", "staging")):
                row = success(owner.post("/v1/agents", json={
                    "name": project + "-" + environment, "project": project, "environment": environment,
                    "owner_id": "workload-owner", "capabilities": ["external.update"],
                }), 201)
                agent_id = row["id"]
                credential = success(owner.post(f"/v1/agents/{agent_id}/credentials", json={}), 201)
                with client(url, credential["token"]) as workload:
                    pending = success(workload.post("/v1/actions/submit", json=action(agent_id, "external.update", "review")))
                agents[project, environment] = (agent_id, credential, pending["id"])

            with client(url, reviewer_token) as reviewer, client(url, developer_token) as developer:
                me = success(reviewer.get("/v1/me"))
                assert me["scope"] == BLUE and me["resource_scopes"] == [BLUE, GREEN]
                assert reviewer.get("/v1/audit").status_code == 403
                assert reviewer.get("/v1/runtime/jobs").status_code == 403
                assert reviewer.get("/scim/v2/Users").status_code == 403

                visible = [agents[key] for key in (("blue", "staging"), ("blue", "production"), ("green", "staging"))]
                expected = {agent_id for agent_id, _, _ in visible}
                assert {item["id"] for item in success(reviewer.get("/v1/agents"))["items"]} == expected
                page = success(reviewer.get("/v1/agents", params={"limit": 1, "offset": 1}))["items"]
                assert [item["id"] for item in page] == [sorted(expected)[1]]
                assert {item["id"] for item in success(reviewer.get("/v1/actions"))["items"]} == {
                    action_id for _, _, action_id in visible
                }
                green_id, green_credential, green_action = agents["green", "staging"]
                assert success(reviewer.get(f"/v1/agents/{green_id}"))["id"] == green_id
                assert success(reviewer.get(f"/v1/agents/{green_id}/revisions"))["items"]
                assert success(reviewer.get(f"/v1/actions/{green_action}"))["id"] == green_action
                assert success(developer.post("/v1/actions/evaluate", json=action(green_id, "external.update", "eval")))
                credential_path = f"/v1/agents/{green_id}/credentials"
                assert success(developer.get(credential_path))["items"][0]["id"] == green_credential["id"]
                assert developer.post(credential_path, json={}).status_code == 403
                assert developer.delete(f"{credential_path}/{green_credential['id']}").status_code == 403
                replacement = success(developer.post(f"{credential_path}/{green_credential['id']}/rotate", json={}), 201)

                for key in (("green", "production"), ("red", "staging")):
                    blocked, _, blocked_action = agents[key]
                    assert reviewer.get(f"/v1/agents/{blocked}").status_code == 404
                    assert reviewer.get(f"/v1/agents/{blocked}/revisions").status_code == 404
                    assert reviewer.get(f"/v1/actions/{blocked_action}").status_code == 404
                    assert reviewer.get(f"/v1/actions/{blocked_action}/receipt").status_code == 404
                    assert developer.post("/v1/actions/evaluate", json=action(blocked, "external.update", "eval")).status_code == 404
                    assert developer.get(f"/v1/agents/{blocked}/credentials").status_code == 404
                    assert reviewer.post(f"/v1/actions/{blocked_action}/approvals", json={"decision": "approve"}).status_code == 404

                path = f"/v1/actions/{green_action}"
                success(reviewer.post(path + "/approvals", json={"decision": "approve"}))
                assert success(owner.get(path))["approvals"][0]["active"] is True
                snapshot = app.state.auth.identify(reviewer_token)
                with app.state.db.transaction(alpha["tenant_id"]) as conn:
                    snapshot = bind_resource_scope(conn, snapshot)
                success(owner.put(_scopes("reviewer"), json={"scopes": [BLUE, {"project": "red"}]}))
                with app.state.db.transaction(alpha["tenant_id"]) as conn:
                    with pytest.raises(HTTPException) as stale:
                        validate_current(conn, snapshot)
                    assert stale.value.status_code == 403

                assert reviewer.get(path).status_code == 404
                assert success(owner.get(path))["approvals"][0]["active"] is False
                with client(url, replacement["token"]) as workload:
                    assert workload.post(path + "/dispatch").status_code == 409
                success(owner.post(path + "/cancel"))
                assert reviewer.post(path + "/approvals", json={"decision": "approve"}).status_code == 404
                assert owner.patch("/v1/members/reviewer/role", json={"role": "security_admin"}).status_code == 409

                legacy = _scopes("reviewer").removesuffix("s")
                assert success(owner.put(legacy, json=GREEN))["environment"] == "staging"
                assert success(reviewer.get("/v1/me"))["resource_scopes"] == [GREEN]
                assert [row["id"] for row in success(reviewer.get("/v1/agents"))["items"]] == [green_id]
                success(owner.put(_scopes("reviewer"), json={"scopes": [BLUE, GREEN]}))
                success(owner.delete(legacy), 204)
                assert "scope" not in success(reviewer.get("/v1/me"))
                assert len(success(reviewer.get("/v1/agents"))["items"]) == 5

    with psycopg.connect(settings.dsn, autocommit=True) as sql:
        with scoped_transaction(sql, alpha["tenant_id"]):
            assert sql.execute(
                "SELECT project FROM principal_additional_resource_scopes WHERE principal_id='reviewer'",
            ).fetchall() == []
            assert sql.execute(
                "SELECT principal_resource_permitted(%s,'workload-owner','green','staging')",
                (beta["tenant_id"],),
            ).fetchone() == (False,)
        with scoped_transaction(sql, beta["tenant_id"]):
            assert sql.execute("SELECT * FROM principal_additional_resource_scopes").fetchall() == []


def test_scim_pause_preserves_grants_but_reactivation_requires_a_new_session(tenants):
    (alpha, _), settings = tenants
    issuer = "https://identity.example.test"
    app = create_app(replace(
        settings, oidc_issuer=issuer, oidc_audience="preview", oidc_jwks_url=issuer + "/keys",
        browser_origin="http://127.0.0.1:5174", browser_client_id="studio",
        browser_authorization_url=issuer + "/authorize", browser_token_url=issuer + "/token",
    ))
    tenant = alpha["tenant_id"]
    with network_app(app) as url, client(url, alpha["credential"]["token"]) as owner:
        user = _user(owner, "Fixture Reviewer")
        member = user["id"]
        group = _group(owner, "Fixture Reviewers", [member])
        success(owner.put(_scopes(member), json={"scopes": [BLUE, GREEN]}))
        credential = success(owner.post(f"/v1/members/{member}/preview-credentials", json={}), 201)
        cookie = f"bs1.{tenant}.{secrets.token_urlsafe(32)}"
        with app.state.db.transaction(tenant) as conn:
            conn.execute("UPDATE principals SET issuer=%s,subject='fixture-reviewer' WHERE id=%s", (issuer, member))
            conn.execute(
                """
                INSERT INTO oidc_browser_sessions (tenant_id,session_digest,principal_id,issuer,subject,expires_at)
                VALUES (%s,%s,%s,%s,'fixture-reviewer',clock_timestamp() + interval '15 minutes')
                """,
                (tenant, token_digest(cookie), member, issuer),
            )
        with (
            client(url, credential["token"]) as prior,
            httpx.Client(base_url=url, cookies={"syndra_browser": cookie}, trust_env=False) as browser,
        ):
            session = success(browser.get("/v1/browser/session"))["session"]
            assert session["principal"]["resource_scopes"] == [BLUE, GREEN]
            assert prior.get("/v1/me").status_code == 200
            user_path = f"/Users/{member}"
            success(_patch(owner, user_path, {"op": "replace", "path": "active", "value": False}))
            assert success(browser.get("/v1/browser/session"))["session"] is None
            assert prior.get("/v1/me").status_code == 401
            success(_patch(owner, user_path, {"op": "replace", "path": "active", "value": True}))
            assert success(browser.get("/v1/browser/session"))["session"] is None
            assert prior.get("/v1/me").status_code == 401
            assert success(owner.get(f"/scim/v2/Groups/{group['id']}"))["members"] == group["members"]
            fresh = success(owner.post(f"/v1/members/{member}/preview-credentials", json={}), 201)
            with client(url, fresh["token"]) as enabled:
                assert success(enabled.get("/v1/me"))["resource_scopes"] == [BLUE, GREEN]
                assert enabled.get("/v1/runtime/jobs").status_code == 403
                success(owner.delete("/scim/v2" + user_path), 204)
                assert enabled.get("/v1/me").status_code == 401
