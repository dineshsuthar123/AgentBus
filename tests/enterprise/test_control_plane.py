"""Exercise real PostgreSQL and TCP entry points against disposable owned resources."""
from __future__ import annotations

import json
import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from uuid import uuid4

import pytest

httpx = pytest.importorskip("httpx")
psycopg = pytest.importorskip("psycopg")
pytest.importorskip("psycopg_pool")
pytest.importorskip("jwt")
pytest.importorskip("opentelemetry.sdk")
uvicorn = pytest.importorskip("uvicorn")

from psycopg.rows import dict_row

from agentbus.enterprise.__main__ import bootstrap
from agentbus.enterprise.app import create_app
from agentbus.enterprise.audit import digest_json, verify_events
from agentbus.enterprise.config import Settings
from agentbus.enterprise.db import migrate


@contextmanager
def network_app(settings: Settings | object):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        application = create_app(settings) if isinstance(settings, Settings) else settings
        server = uvicorn.Server(uvicorn.Config(application, log_level="warning", access_log=False))
        runner = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        runner.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and runner.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert server.started, "The TCP control plane failed startup"
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            runner.join(timeout=8)
            assert not runner.is_alive()


@pytest.fixture
def tenants():
    admin = os.getenv("SYNDRA_ENTERPRISE_TEST_ADMIN_DSN")
    service = os.getenv("SYNDRA_ENTERPRISE_TEST_DSN")
    if not (admin and service):
        pytest.skip("Provide disposable PostgreSQL admin and restricted-role test DSNs")
    migrate(admin)
    assert migrate(admin) == []
    ids = [f"test-{uuid4().hex[:12]}" for _ in range(2)]
    with psycopg.connect(admin, row_factory=dict_row, autocommit=True) as connection:
        organizations = [bootstrap(connection, tenant, tenant, "owner", 3600) for tenant in ids]
    return organizations, Settings(service, preview=True)


def client(url, token):
    return httpx.Client(base_url=url, headers={"Authorization": f"Bearer {token}"}, timeout=10, trust_env=False)


def success(response, status=200):
    assert response.status_code == status, response.text
    return response.json() if response.content else None


def add_member(owner, name, role):
    success(owner.post("/v1/members", json={"id": name, "role": role}), 201)
    return success(owner.post(f"/v1/members/{name}/preview-credentials", json={}), 201)["token"]


def add_agent(owner, *capabilities):
    agent = success(owner.post("/v1/agents", json={
        "name": "Governed connector", "environment": "test", "capabilities": list(capabilities),
    }), 201)
    credential = success(owner.post(f"/v1/agents/{agent['id']}/credentials", json={}), 201)
    return agent["id"], credential


def action(agent, operation, key, *, resource="counter:sample", arguments=None):
    return {
        "agent_id": agent, "operation": operation, "resource": resource,
        "idempotency_key": key, "arguments": arguments or {},
    }


def test_governed_counter_approvals_revocation_and_persistence(tenants):
    (alpha, beta), settings = tenants
    with network_app(settings) as url:
        with client(url, alpha["credential"]["token"]) as owner, client(url, beta["credential"]["token"]) as outsider:
            verify_token = add_member(owner, "approver", "approver")
            security_token = add_member(owner, "security", "security_admin")
            agent_id, credential = add_agent(owner, "postgres.counter.set", "unknown.run")
            with client(url, credential["token"]) as service, client(url, verify_token) as reviewer, client(url, security_token) as security:
                counter = action(agent_id, "postgres.counter.set", "approved-once", arguments={"expected_revision": 0, "value": 21})
                assert success(service.get("/v1/me"))["agent_id"] == agent_id
                assert outsider.get(f"/v1/agents/{agent_id}").status_code == 404
                assert success(outsider.get("/v1/agents"))["items"] == []
                assert service.post("/v1/policies", json={"rules": []}).status_code == 403
                assert success(service.post("/v1/actions/evaluate", json=counter))["effect"] == "DENY"
                old = success(service.post("/v1/actions/submit", json=counter))
                assert old["state"] == "DENIED"
                assert service.post(f"/v1/actions/{old['id']}/execute").status_code == 409
                assert owner.get("/v1/counters/sample").status_code == 404
                rules = {"rules": [
                    {"name": "Two-role gate", "effect": "REQUIRE_APPROVAL", "operation": "postgres.counter.set",
                     "resource_prefix": "counter:", "approval_stages": [{"role": "approver"}, {"role": "security_admin"}]},
                    {"name": "Independent read", "effect": "REQUIRE_ADDITIONAL_VERIFICATION",
                     "operation": "postgres.counter.set"},
                ]}
                success(owner.post("/v1/policies", json=rules), 201)
                counter["idempotency_key"] = "next"
                pending = success(service.post("/v1/actions/submit", json=counter))
                action_id = pending["id"]
                endpoint = f"/v1/actions/{action_id}"
                assert pending["state"] == "PENDING_APPROVAL"
                assert outsider.get(endpoint).status_code == 404
                assert service.post(f"{endpoint}/execute").status_code == 409
                review = {"decision": "approve"}
                assert security.post(f"{endpoint}/approvals", json=review).status_code == 403
                assert success(reviewer.post(f"{endpoint}/approvals", json=review))["state"] == "PENDING_APPROVAL"
                assert success(security.post(f"{endpoint}/approvals", json=review))["state"] == "READY"
                modified = {**counter, "arguments": {**counter["arguments"], "value": 22}}
                assert service.post("/v1/actions/submit", json=modified).status_code == 409
                assert service.post(f"{endpoint}/dispatch").status_code == 403
                assert service.post(f"{endpoint}/complete", json={"reported": {"verified": True}}).status_code == 403
                assert success(service.post(f"{endpoint}/execute"))["verification_state"] == "VERIFIED_SUCCESS"
                assert service.post(f"{endpoint}/execute").status_code == 409
                assert success(owner.get("/v1/counters/sample")) == {"value": 21, "revision": 1, "last_action_id": action_id}
                assert outsider.get("/v1/counters/sample").status_code == 404
                receipt = success(owner.get(f"{endpoint}/receipt"))
                assert receipt["sha256"] == digest_json(receipt["receipt"])
                assert receipt["receipt"]["observation"]["action_marker_matches"]

                # A reviewed action cannot cross a policy publication boundary.
                counter["idempotency_key"] = "stale"
                counter["arguments"] = {"value": 33, "expected_revision": 1}
                stale = success(service.post("/v1/actions/submit", json=counter))["id"]
                success(reviewer.post(f"/v1/actions/{stale}/approvals", json=review))
                success(security.post(f"/v1/actions/{stale}/approvals", json=review))
                success(owner.post("/v1/policies", json=rules), 201)
                assert service.post(f"/v1/actions/{stale}/execute").status_code == 409
                for attempt in range(3):
                    success(service.post("/v1/actions/submit", json=action(agent_id, "unknown.run", f"denied-{attempt}")))
                alerts = success(owner.get("/v1/security/alerts"))["items"]
                assert alerts[0]["agent_id"] == agent_id and alerts[0]["rule"] == "repeated_denials"
                success(security.post(f"/v1/security/alerts/{alerts[0]['id']}/acknowledge"))
                case = success(security.post("/v1/security/incidents", json={
                    "title": "Repeated policy denials", "assignee_id": "security", "alerts": [alerts[0]["id"]],
                }), 201)
                case_url = f"/v1/security/incidents/{case['id']}"
                assert outsider.get(case_url).status_code == 404
                trail = success(security.get(case_url))["timeline"]
                assert {"action.submitted", "security.alert.opened", "security.incident.created"}.issubset({item["kind"] for item in trail})
                assert success(security.patch(case_url, json={"state": "INVESTIGATING"}))["state"] == "INVESTIGATING"
                compliance = success(owner.get("/v1/compliance/evidence"))
                assert compliance["sha256"] == digest_json(compliance["package"])
                assert len(compliance["package"]["items"]) == 6
                assert all(item["applicability"] == "UNASSESSED" for item in compliance["package"]["items"])
                assert success(owner.get("/v1/observability/summary"))["agents"]["total"] == 1
                success(owner.delete(f"/v1/agents/{agent_id}/credentials/{credential['id']}"), 204)
                assert service.get("/v1/me").status_code == 401
                assert outsider.get("/v1/audit/export").json()["tenant_id"] == beta["tenant_id"]
                export = success(owner.get("/v1/audit/export"))
                assert export["integrity_valid"]
                assert verify_events(export["events"], after=0, previous_digest="")
                tampered = deepcopy(export["events"])
                tampered[-1]["details"]["unexpected"] = "change"
                assert not verify_events(tampered, after=0, previous_digest="")

    with network_app(settings) as restarted:
        with client(restarted, alpha["credential"]["token"]) as owner:
            assert success(owner.get(endpoint))["verification_state"] == "VERIFIED_SUCCESS"
            assert success(owner.get("/v1/audit/export"))["integrity_valid"]
            assert success(owner.get("/v1/counters/sample"))["revision"] == 1


def test_real_service_role_fail_closed_and_quota_race(tenants):
    (alpha, beta), settings = tenants
    with psycopg.connect(settings.dsn, row_factory=dict_row) as connection:
        connection.execute("SET LOCAL search_path = syndra_enterprise, pg_catalog")
        assert connection.execute("SELECT count(*) AS count FROM organizations").fetchone()["count"] == 0
        connection.execute("SELECT set_config('syndra.tenant_id', %s, true)", (alpha["tenant_id"],))
        assert connection.execute("SELECT id FROM organizations").fetchall() == [{"id": alpha["tenant_id"]}]
        with pytest.raises(psycopg.errors.InsufficientPrivilege), connection.transaction():
            connection.execute("UPDATE audit_events SET digest = 'tampered'")
        with pytest.raises(psycopg.errors.InsufficientPrivilege), connection.transaction():
            connection.execute(
                "INSERT INTO principals (tenant_id,id,role) VALUES (%s,'cross-scope','viewer')", (beta["tenant_id"],),
            )

    with network_app(settings) as url:
        with client(url, alpha["credential"]["token"]) as owner:
            agent_id, credential = add_agent(owner, "tool.run")
            success(owner.patch("/v1/usage", json={"monthly_action_limit": 4}))
            success(owner.post("/v1/policies", json={"rules": [{"name": "Permit", "effect": "ALLOW", "operation": "tool.run"}]}), 201)
            assert owner.post("/v1/policies", content=b"x" * (260 * 1024)).status_code == 413

            def submit(index):
                with client(url, credential["token"]) as service:
                    resp = service.post("/v1/actions/submit", json=action(agent_id, "tool.run", f"attempt-{index}"))
                    return index, resp.status_code, resp.json()

            with ThreadPoolExecutor(max_workers=12) as executor:
                responses = list(executor.map(submit, range(12)))
            accepted = [(index, result) for index, status, result in responses if status == 200]
            assert len(accepted) == 4
            assert [status for _, status, _ in responses].count(429) == 8
            assert success(owner.get("/v1/usage"))["actions"] == 4
            index, result = accepted[0]
            assert submit(index)[2]["id"] == result["id"]
            assert success(owner.get("/v1/usage"))["actions"] == 4


def test_scim_deprovision_revokes_existing_token(tenants):
    (alpha, _), settings = tenants
    with network_app(settings) as url:
        with client(url, alpha["credential"]["token"]) as owner:
            provisioned = success(owner.post("/scim/v2/Users", json={
                "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
                "userName": "test-provisioned-person", "externalId": "external-synthetic",
            }), 201)
            token = success(owner.post(f"/v1/members/{provisioned['id']}/preview-credentials", json={}), 201)["token"]
            with client(url, token) as session:
                assert success(session.get("/v1/me"))["role"] == "viewer"
                updated = success(owner.patch(
                    f"/scim/v2/Users/{provisioned['id']}",
                    headers={"Content-Type": "application/scim+json"},
                    content=json.dumps({
                        "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                        "Operations": [{"op": "replace", "path": "active", "value": False}],
                    }),
                ))
                assert updated["active"] is False
                assert session.get("/v1/me").status_code == 401


def test_real_mcp_gate_and_postgres_actions(tenants, tmp_path):
    pytest.importorskip("mcp.server")
    from mcp.server import MCPServer

    from agentbus.enterprise.sdk import GatewayClient, McpCallError

    (alpha, beta), settings = tenants
    target = MCPServer("Independent enterprise acceptance peer", version="1")
    effects = []

    @target.tool()
    def read() -> str:
        return effects[-1] if effects else "empty"

    @target.tool()
    def write(value: str) -> str:
        effects.append(value)
        return value

    @target.tool()
    def prohibited(value: str) -> str:
        effects.append(value)
        return value

    with network_app(target.streamable_http_app(json_response=False, stateless_http=True)) as upstream:
        args = {"type": "object", "required": ["value"], "properties": {"value": {"type": "string"}}}
        catalog = [{
            "tenant": alpha["tenant_id"], "name": "independent", "endpoint": upstream + "/mcp",
            "revision": "one", "allow_private": True, "allow_development_http": True, "tools": [
                {"name": "read", "risk": "read_only", "revision": "1"},
                {"name": "write", "input_schema": args, "revision": "1"},
                {"name": "prohibited", "input_schema": args, "revision": "1"},
            ],
        }]
        source = tmp_path / "catalog.json"
        source.write_text(json.dumps(catalog), encoding="utf-8")
        with network_app(replace(settings, mcp_connectors=str(source))) as url:
            with client(url, alpha["credential"]["token"]) as owner, client(url, beta["credential"]["token"]) as outsider:
                reviewer_token = add_member(owner, "reviewer", "approver")
                agent_id, credential = add_agent(owner, "tools/call")
                _, other_credential = add_agent(outsider, "tools/call")
                rules = {"rules": [
                    {"name": "Read", "effect": "ALLOW", "operation": "tools/call", "resource": "mcp:independent:read"},
                    {"name": "Write", "effect": "REQUIRE_APPROVAL", "operation": "tools/call", "resource": "mcp:independent:write",
                     "approval_stages": [{"role": "approver"}]},
                ]}
                success(owner.post("/v1/policies", json=rules), 201)
                endpoint = url + "/v1/mcp/independent"
                gateway = GatewayClient(endpoint, credential["token"])
                other_gateway = GatewayClient(endpoint, other_credential["token"])
                assert gateway.call_tool("read", {})["content"][0]["text"] == "empty"
                with pytest.raises(McpCallError) as tenant_denied:
                    other_gateway.list_tools()
                assert tenant_denied.value.status == 404
                with pytest.raises(McpCallError) as denied:
                    gateway.call_tool("prohibited", {"value": "denied"}, idempotency_key="denied")
                assert denied.value.status == 403 and effects == []
                with pytest.raises(McpCallError) as blocked:
                    gateway.call_tool("write", {"value": "one"}, idempotency_key="approval")
                assert blocked.value.code == 1001 and effects == []
                action_id = blocked.value.action_id
                with client(url, reviewer_token) as reviewer, client(url, credential["token"]) as identity:
                    reviewed = success(reviewer.get(f"/v1/actions/{action_id}"))
                    assert reviewed["arguments"]["input"] == {"value": "one"}
                    success(reviewer.post(f"/v1/actions/{action_id}/approvals", json={"decision": "approve"}))
                    assert identity.post(f"/v1/actions/{action_id}/dispatch").status_code == 403
                    with pytest.raises(McpCallError) as modified:
                        gateway.call_tool("write", {"value": "two"}, idempotency_key="approval")
                    assert modified.value.status == 409 and not effects
                    assert gateway.call_tool("write", {"value": "one"}, idempotency_key="approval")["content"][0]["text"] == "one"
                    assert effects == ["one"]
                    result = success(owner.get(f"/v1/actions/{action_id}"))
                    assert result["agent_id"] == agent_id
                    assert result["verification_state"] == "UNVERIFIABLE"
                    with pytest.raises(McpCallError):
                        gateway.call_tool("write", {"value": "one"}, idempotency_key="approval")
                    assert effects == ["one"]


def test_rfc9068_oauth_network_jwks_and_scim_deprovision(tenants, tmp_path):
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from fastapi import FastAPI

    (tenant, other), defaults = tenants
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    published_jwk = {**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())), "kid": "acceptance-jwk"}
    identity_server = FastAPI()

    @identity_server.get("/jwks")
    def jwks():
        return {"keys": [published_jwk]}

    actor_id = "identity-operator"
    issuer_url = "https://acceptance.identity.example"
    audience = "https://acceptance.syndra.example"
    mcp_origin = "https://mcp.acceptance.syndra.example"
    with network_app(identity_server) as identity:
        catalog = tmp_path / "mcp-oauth.json"
        catalog.write_text(json.dumps([{
            "tenant": tenant["tenant_id"], "name": name, "endpoint": identity + "/mcp",
            "revision": "one", "allow_private": True, "allow_development_http": True,
        } for name in ("first", "second")]), encoding="utf-8")
        settings = replace(defaults, oidc_issuer=issuer_url, oidc_audience=audience, oidc_jwks_url=identity + "/jwks",
                           mcp_connectors=str(catalog), mcp_public_base_url=mcp_origin)

        def issue(subject, *, scopes="syndra:api", **changes):
            now = int(time.time())
            claims = {
                "iss": issuer_url, "aud": audience, "sub": subject, "scope": scopes,
                "iat": now, "exp": now + 180, "jti": uuid4().hex, "client_id": "acceptance",
                "syndra_org": tenant["tenant_id"], **changes,
            }
            return jwt.encode(claims, key, algorithm="RS256", headers={"typ": "at+jwt", "kid": "acceptance-jwk"})

        with network_app(settings) as url, client(url, tenant["credential"]["token"]) as owner:
            success(owner.post("/v1/members", json={
                "id": actor_id, "role": "security_admin", "issuer": issuer_url, "subject": "provisioning-operator",
            }), 201)
            with client(url, issue("provisioning-operator", scopes="syndra:api scim:write")) as provisioning:
                assert success(provisioning.get("/v1/me"))["id"] == actor_id
                item = success(provisioning.post("/scim/v2/Users", json={
                    "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"], "userName": "new-operator",
                }), 201)
                with psycopg.connect(os.environ["SYNDRA_ENTERPRISE_TEST_ADMIN_DSN"]) as conn:
                    conn.execute(
                        "UPDATE syndra_enterprise.principals SET issuer = %s,subject = %s WHERE tenant_id = %s AND id = %s",
                        (issuer_url, "scim-subject", tenant["tenant_id"], item["id"]),
                    )
                with client(url, issue("scim-subject")) as viewer:
                    assert success(viewer.get("/v1/me"))["role"] == "viewer"
                    assert viewer.get("/v1/me", headers={"x-syndra-organization": "missing-tenant"}).status_code == 401
                    success(provisioning.delete(f"/scim/v2/Users/{item['id']}"), 204)
                    assert viewer.get("/v1/me").status_code == 401
                for invalid in (
                    issue("provisioning-operator", aud="urn:wrong"),
                    issue("provisioning-operator", iss="https://untrusted.example"),
                    issue("provisioning-operator", exp=int(time.time()) - 1),
                    issue("provisioning-operator", scopes="other:api"),
                ):
                    with client(url, invalid) as outsider:
                        assert outsider.get("/v1/me").status_code == 401
            agent_id, _ = add_agent(owner, "registered.read")
            binding = success(owner.put(f"/v1/agents/{agent_id}/workload-identity", json={"subject": "workload-42"}))
            from agentbus.enterprise.gateway.wire import META_CAPABILITIES, META_VERSION, VERSION

            first = mcp_origin + "/v1/mcp/first"
            second = mcp_origin + "/v1/mcp/second"
            discovery = {
                "jsonrpc": "2.0", "id": 1, "method": "server/discover",
                "params": {"_meta": {META_VERSION: VERSION, META_CAPABILITIES: {}}},
            }

            def discover(label, token):
                with client(url, token) as session:
                    return session.post("/v1/mcp/" + label, json=discovery, headers={
                        "accept": "application/json, text/event-stream", "mcp-method": "server/discover",
                        "mcp-protocol-version": VERSION,
                    })

            resource_token = issue("workload-42", scopes="mcp", aud=first)
            assert success(discover("first", resource_token))["result"]["supportedVersions"] == [VERSION]
            assert discover("second", resource_token).status_code == 401
            assert discover("first", issue("workload-42", scopes="mcp", aud=second)).status_code == 401
            assert discover("first", issue("workload-42", scopes="mcp")).status_code == 401
            assert discover("first", issue("workload-42", scopes="syndra:api", aud=first)).status_code == 401
            assert discover("first", issue("workload-42", scopes="mcp", aud=first,
                                           iss="https://different-authority.example")).status_code == 401
            assert discover("first", issue("workload-42", scopes="mcp", aud=first,
                                           syndra_org=other["tenant_id"])).status_code == 401
            with client(url, resource_token) as resource_client:
                assert resource_client.get("/v1/me").status_code == 401
            with client(url, issue("workload-42")) as agent:
                assert success(agent.get("/v1/me")) == {
                    "id": binding["principal_id"], "role": "service_agent", "agent_id": agent_id, "tenant_id": tenant["tenant_id"],
                }
                success(owner.delete(f"/v1/agents/{agent_id}/workload-identity"), 204)
                assert agent.get("/v1/me").status_code == 401
                assert discover("first", resource_token).status_code == 401


def test_registered_git_and_http_read_only_observers(tenants, tmp_path):
    import shutil
    import subprocess

    from fastapi import FastAPI

    git = shutil.which("git")
    if git is None:
        pytest.skip("Git is required for the repository observer")
    repository = tmp_path / "owned"
    subprocess.run((git, "init", "-b", "main", str(repository)), capture_output=True, check=True)
    subprocess.run((git, "-C", str(repository), "-c", "user.name=Acceptance", "-c", "user.email=acceptance@example.test",
                    "commit", "--allow-empty", "-m", "Owned fixture"), capture_output=True, check=True)
    head = subprocess.check_output((git, "-C", str(repository), "rev-parse", "HEAD"), text=True).strip()

    (tenant, _), defaults = tenants
    document = {"registered": "owned-preview-state", "revision": 2}
    upstream = FastAPI()

    @upstream.get("/state")
    def current_state():
        return document

    with network_app(upstream) as peer:
        path = tmp_path / "observers.json"
        path.write_text(json.dumps([
            {"tenant": tenant["tenant_id"], "name": "repo", "kind": "git", "location": str(repository / ".git")},
            {"tenant": tenant["tenant_id"], "name": "state", "kind": "http", "location": peer + "/state",
             "allow_private": True, "development_http": True},
        ]), encoding="utf-8")
        with network_app(replace(defaults, observers=str(path))) as url, client(url, tenant["credential"]["token"]) as owner:
            operations = ("git.ref.verify", "http.document.verify")
            agent, credential = add_agent(owner, *operations)
            success(owner.post("/v1/policies", json={"rules": [
                {"name": op, "operation": op, "effect": "REQUIRE_ADDITIONAL_VERIFICATION"} for op in operations
            ]}), 201)
            observations = (
                (operations[0], "git:repo", {"ref": "refs/heads/main", "commit": head}, "VERIFIED_SUCCESS"),
                (operations[1], "http:state", {"sha256": digest_json(document)}, "VERIFIED_SUCCESS"),
                (operations[1], "http:state", {"sha256": "0"*64}, "VERIFIED_FAILURE"),
                (operations[0], "git:missing", {"ref": "refs/heads/main", "commit": head}, None),
            )
            with client(url, credential["token"]) as identity:
                for index, (operation, resource, args, expected) in enumerate(observations):
                    result = success(identity.post("/v1/actions/submit", json=action(
                        agent, operation, f"observed-{index}", resource=resource, arguments=args,
                    )))
                    endpoint = f"/v1/actions/{result['id']}"
                    assert identity.post(endpoint + "/dispatch").status_code == 403
                    response = identity.post(endpoint + "/execute")
                    if expected is None:
                        assert response.status_code == 404
                        continue
                    saved = success(response)
                    assert saved["verification_state"] == expected and saved["observation"]["source"]
                    assert success(identity.get(endpoint + "/receipt"))["receipt"]["verification_state"] == expected


def test_action_inputs_are_tenant_scoped_and_reloaded_for_dispatch(tenants):
    from fastapi import HTTPException

    from agentbus.enterprise.actions import _action_inputs, agent_row
    from agentbus.enterprise.db import Database
    from agentbus.enterprise.policy import load_policy

    (alpha, beta), settings = tenants
    db = Database(settings.dsn)
    db.open()
    try:
        with network_app(settings) as url, client(url, alpha["credential"]["token"]) as owner:
            operation = "review.preview"
            agent, credential = add_agent(owner, operation)
            with db.transaction(beta["tenant_id"]) as conn:
                with pytest.raises(HTTPException) as exc:
                    _action_inputs(conn, agent)
                assert exc.value.status_code == 404
            with db.transaction(alpha["tenant_id"]) as conn:
                row, version, rules, revision = _action_inputs(conn, agent)
                assert row == agent_row(conn, agent)
                assert (version, rules) == load_policy(conn) == (0, [])
                assert revision > 0
            success(owner.post("/v1/policies", json={"rules": [
                {"name": "Fixture", "operation": operation, "effect": "ALLOW"},
            ]}), 201)
            with client(url, credential["token"]) as service:
                form = action(agent, operation, "review-once", resource="owned:preview")
                proposal = success(service.post("/v1/actions/submit", json=form))
                assert proposal["state"] == "READY"
                success(owner.patch(f"/v1/agents/{agent}", json={"name": "Changed revision"}))
                with db.transaction(alpha["tenant_id"]) as conn:
                    row, version, rules, updated = _action_inputs(conn, agent)
                    assert row == agent_row(conn, agent)
                    assert (version, rules) == load_policy(conn) and version == 1
                    assert updated > revision
                response = service.post(f"/v1/actions/{proposal['id']}/dispatch")
                assert response.status_code == 409
                assert "Agent or policy changed" in response.json()["detail"]
    finally:
        db.close()
