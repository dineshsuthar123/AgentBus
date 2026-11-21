"""Verify scoped membership and live approval revalidation across project boundaries."""

from test_control_plane import action, add_member, client, network_app, success, tenants  # noqa: F401


def test_project_access_filters_actions_and_invalidates_moved_approver(tenants):
    (alpha, beta), settings = tenants
    with network_app(settings) as url, client(url, alpha["credential"]["token"]) as owner, client(url, beta["credential"]["token"]) as outsider:
        approver_token = add_member(owner, "scoped-reviewer", "approver")
        alternate_token = add_member(owner, "alternate-reviewer", "approver")
        assert outsider.put("/v1/members/scoped-reviewer/resource-scope", json={"project": "blue"}).status_code == 404
        url_scope = "/v1/members/scoped-reviewer/resource-scope"
        success(owner.put(url_scope, json={"project": "blue", "environment": "staging"}))
        success(owner.post("/v1/policies", json={"rules": [{
            "name": "Require reviewer", "effect": "REQUIRE_APPROVAL", "operation": "external.update",
            "approval_stages": [{"role": "approver"}],
        }]}), 201)
        agents = []
        for project, env in (("blue", "staging"), ("blue", "production"), ("green", "staging")):
            agent = success(owner.post("/v1/agents", json={
                "name": project + "-" + env, "project": project, "environment": env,
                "capabilities": ["external.update"],
            }), 201)["id"]
            credential = success(owner.post(f"/v1/agents/{agent}/credentials", json={}), 201)
            with client(url, credential["token"]) as workload:
                pending = success(workload.post("/v1/actions/submit", json=action(agent, "external.update", "review")))
            agents.append((agent, credential["token"], pending))

        with client(url, approver_token) as reviewer, client(url, alternate_token) as alternate:
            permitted = agents[0][2]["id"]
            path = f"/v1/actions/{permitted}"
            assert success(reviewer.get("/v1/me"))["scope"] == {"project": "blue", "environment": "staging"}
            assert [item["id"] for item in success(reviewer.get("/v1/agents"))["items"]] == [agents[0][0]]
            assert [item["id"] for item in success(reviewer.get("/v1/actions"))["items"]] == [permitted]
            assert reviewer.get("/v1/audit").status_code == 403
            assert reviewer.get("/v1/runtime/jobs").status_code == 403
            for agent_id, _, pending in agents[1:]:
                assert reviewer.get(f"/v1/agents/{agent_id}").status_code == 404
                assert reviewer.get(f"/v1/agents/{agent_id}/revisions").status_code == 404
                assert reviewer.get(f"/v1/actions/{pending['id']}").status_code == 404
                assert reviewer.get(f"/v1/actions/{pending['id']}/receipt").status_code == 404
                assert reviewer.post(f"/v1/actions/{pending['id']}/approvals", json={"decision": "approve"}).status_code == 404

            success(reviewer.post(path + "/approvals", json={"decision": "approve"}))
            success(owner.put(url_scope, json={"project": "green", "environment": "staging"}))
            assert reviewer.get(path).status_code == 404
            with client(url, agents[0][1]) as workload:
                assert workload.post(path + "/dispatch").status_code == 409
                assert success(owner.get(path))["approvals"][0]["active"] is False
                success(alternate.post(path + "/approvals", json={"decision": "approve"}))
                success(workload.post(path + "/dispatch"))
            success(owner.delete(url_scope), 204)
            assert len(success(reviewer.get("/v1/agents"))["items"]) == 3
