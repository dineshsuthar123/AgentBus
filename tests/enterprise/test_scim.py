"""SCIM lifecycle and protocol checks using the production HTTP and PostgreSQL entry points."""

from concurrent.futures import ThreadPoolExecutor

from test_control_plane import add_member, client, network_app, success, tenants  # noqa: F401

from agentbus.enterprise.scim_protocol import CORE, GROUP, MESSAGES, PATCH, USER

SCIM = "/scim/v2"


def _user(http, username, **attrs):
    response = http.post(SCIM + "/Users", json={"schemas": [USER], "userName": username, **attrs})
    row = success(response, 201)
    assert response.headers["content-type"] == "application/scim+json"
    assert response.headers["location"] == row["meta"]["location"]
    assert response.headers["etag"] == row["meta"]["version"]
    return row


def _group(http, name, members=(), **attrs):
    response = http.post(SCIM + "/Groups", json={
        "schemas": [GROUP], "displayName": name, "members": [{"value": member} for member in members], **attrs,
    })
    return success(response, 201)


def _patch(http, resource, *operations, version=None):
    headers = {"If-Match": version} if version else {}
    return http.patch(SCIM + resource, json={"schemas": [PATCH], "Operations": list(operations)}, headers=headers)


def _error(response, status, scim_type=None):
    row = success(response, status)
    assert response.headers["content-type"] == "application/scim+json"
    assert row["schemas"] == [MESSAGES + "Error"]
    assert row["status"] == str(status)
    if scim_type:
        assert row["scimType"] == scim_type


def test_scim_user_filters_projection_versioning_and_delete(tenants):
    (alpha, beta), settings = tenants
    with network_app(settings) as url, client(url, alpha["credential"]["token"]) as owner, client(url, beta["credential"]["token"]) as other:
        config = success(owner.get(SCIM + "/ServiceProviderConfig"))
        assert config["schemas"] == [CORE + "ServiceProviderConfig"]
        assert config["etag"]["supported"] and config["patch"]["supported"]
        assert {row["id"] for row in success(owner.get(SCIM + "/Schemas"))["Resources"]} == {USER, GROUP}
        assert success(owner.get(SCIM + "/ResourceTypes/Group"))["endpoint"] == "/Groups"

        user = _user(owner, "Alice", displayName="Alice Rivera", externalId="Alice-01",
                     name={"givenName": "Alice", "familyName": "Rivera"},
                     emails=[{"value": "a@example.test", "type": "work", "primary": True}])
        second = _user(owner, "bob", active=False)
        route = SCIM + "/Users/" + user["id"]
        _user(other, "Alice")
        _error(owner.post(SCIM + "/Users", json={"schemas": [USER], "userName": "ALICE"}), 409, "uniqueness")
        _error(other.get(route), 404)

        query = 'userName sw "a" and emails[type eq "WORK" and value ew "@example.test"] and not (active eq false)'
        result = success(owner.get(SCIM + "/Users", params={"filter": query, "attributes": "name.givenName,userName"}))
        assert result["totalResults"] == 1
        assert result["Resources"] == [{
            "id": user["id"], "schemas": [USER], "name": {"givenName": "Alice"}, "userName": "Alice",
        }]
        sorted_page = success(owner.post(SCIM + "/Users/.search", json={
            "schemas": [MESSAGES + "SearchRequest"], "sortBy": "userName", "sortOrder": "descending",
            "count": 1, "startIndex": 1, "excludedAttributes": ["groups"],
        }))
        assert sorted_page["totalResults"] == 2 and sorted_page["Resources"][0]["id"] == second["id"]
        assert "groups" not in sorted_page["Resources"][0]
        total = success(owner.get(SCIM + "/Users", params={"count": 0}))
        assert total["totalResults"] == 2 and total["Resources"] == []
        _error(owner.get(SCIM + "/Users", params={"filter": 'active co "yes"'}), 400, "invalidFilter")
        _error(owner.get(SCIM + "/Users", params={"filter": "not ((username eq )"}), 400, "invalidFilter")
        _error(owner.get(SCIM + "/Users", params={"attributes": "id", "excludedAttributes": "title"}), 400, "invalidValue")
        assert owner.get(route, headers={"If-None-Match": user["meta"]["version"]}).status_code == 304

        updated = success(_patch(
            owner, "/Users/" + user["id"],
            {"op": "replace", "value": {"DISPLAYNAME": "Alice Chen", "NAME": {"FAMILYNAME": "Chen"}}},
            {"op": "add", "path": "emails", "value": [{"value": "alice@example.test", "type": "alternate", "primary": True}]},
            version=user["meta"]["version"],
        ))
        assert updated["name"] == {"givenName": "Alice", "familyName": "Chen"}
        assert [email["primary"] for email in updated["emails"]] == [False, True]
        assert updated["meta"]["version"] != user["meta"]["version"]
        _error(_patch(owner, "/Users/" + user["id"], {"op": "replace", "path": "active", "value": False},
                     version=user["meta"]["version"]), 412)
        _error(_patch(owner, "/Users/" + user["id"],
                      {"op": "replace", "path": "displayName", "value": "Rolled back"},
                      {"op": "replace", "path": "groups", "value": []}), 400, "mutability")
        assert success(owner.get(route))["displayName"] == "Alice Chen"

        replaced = success(owner.put(route, json={"schemas": [USER], "id": second["id"], "userName": "alice-2"}))
        assert replaced["id"] == user["id"] and "emails" not in replaced
        success(owner.delete(route, headers={"If-Match": replaced["meta"]["version"]}), 204)
        _error(owner.get(route), 404)
        new = _user(owner, "alice-2", externalId="Alice-01")
        assert new["id"] != user["id"]


def test_scim_group_memberships_are_versioned_atomic_and_tenant_scoped(tenants):
    (alpha, beta), settings = tenants
    with network_app(settings) as url, client(url, alpha["credential"]["token"]) as owner, client(url, beta["credential"]["token"]) as other:
        one, two = [_user(owner, f"member-{n}") for n in (1, 2)]
        foreign = _user(other, "foreign-member")
        group = _group(owner, "Engineering", [one["id"]], externalId="team-in-directory")
        group_path = "/Groups/" + group["id"]
        route = SCIM + group_path
        one_route = SCIM + "/Users/" + one["id"]
        assert group["members"][0]["value"] == one["id"]
        directory_groups = success(owner.get("/v1/directory/groups"))["items"]
        assert len(directory_groups) == 1 and directory_groups[0]["members"] == 1
        assert {item["id"] for item in success(owner.get("/v1/directory/users"))["items"]} == {one["id"], two["id"]}
        assert success(other.get("/v1/directory/groups"))["items"] == []
        linked = success(owner.get(one_route))
        assert linked["groups"][0]["value"] == group["id"]
        assert linked["meta"]["version"] != one["meta"]["version"]
        _error(other.get(route), 404)
        _error(_patch(
            owner, group_path,
            {"op": "replace", "path": "displayName", "value": "Must roll back"},
            {"op": "add", "path": "members", "value": [{"value": foreign["id"]}]},
        ), 400, "invalidValue")
        assert success(owner.get(route))["displayName"] == "Engineering"
        filtered = success(owner.get(SCIM + "/Groups", params={"filter": f'members[value eq "{one["id"]}"]'}))
        assert filtered["totalResults"] == 1

        previous_version = group["meta"]["version"]

        def rename(name):
            return _patch(owner, group_path, {"op": "replace", "path": "displayName", "value": name}, version=previous_version)

        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(response.status_code for response in pool.map(rename, ("Name A", "Name B"))) == [200, 412]

        patched = success(_patch(
            owner, group_path,
            {"op": "remove", "path": f'members[value eq "{one["id"]}"]'},
            {"op": "add", "path": "members", "value": [{"value": two["id"], "$ref": "legacy-value"}]},
        ))
        assert [record["value"] for record in patched["members"]] == [two["id"]]
        assert patched["members"][0]["$ref"].endswith(two["id"])
        assert success(owner.get(one_route))["groups"] == []
        two_route = SCIM + "/Users/" + two["id"]
        success(owner.delete(two_route), 204)
        group_after_delete = success(owner.get(route))
        assert not group_after_delete["members"]
        assert group_after_delete["meta"]["version"] != patched["meta"]["version"]
        replaced = success(owner.put(route, json={"schemas": [GROUP], "displayName": "Engineering", "members": [{"value": one["id"]}]}))
        assert replaced["members"][0]["value"] == one["id"]
        success(owner.delete(route), 204)
        _error(owner.get(route), 404)
        assert success(owner.get(one_route))["groups"] == []


def test_scim_delegated_credential_binding_and_revocation(tenants):
    (alpha, beta), settings = tenants
    with network_app(settings) as url, client(url, alpha["credential"]["token"]) as owner, client(url, beta["credential"]["token"]) as other:
        provisioner_token = add_member(owner, "directory-operator", "security_admin")
        with client(url, provisioner_token) as issuer:
            credential = success(issuer.post("/v1/directory/credentials", json={"label": "Company IdP"}), 201)
        with client(url, credential["token"]) as integration:
            account = _user(integration, "IdP lifecycle")
            assert integration.get("/v1/me").status_code == 401
            assert integration.get("/v1/directory/credentials").status_code == 401
            _error(integration.get(SCIM + "/Users", headers={"X-Syndra-Organization": beta["tenant_id"]}), 401)
            assert other.delete("/v1/directory/credentials/" + credential["id"]).status_code == 404
            _error(other.get(SCIM + "/Users/" + account["id"]), 404)
            records = success(owner.get("/v1/directory/credentials"))["items"]
            assert records[0]["id"] == credential["id"] and "token" not in records[0] and "token_digest" not in records[0]
            success(owner.post("/v1/directory/credentials/" + credential["id"] + "/revoke"), 204)
            _error(integration.get(SCIM + "/Users"), 401)
        issued = success(owner.post("/v1/directory/credentials", json={"label": "Fresh connector", "ttl_hours": 1}), 201)
        with client(url, issued["token"]) as new_client:
            member = _user(new_client, "Active subject")
            path = SCIM + "/Users/" + member["id"]
            member_token = success(owner.post(f"/v1/members/{member['id']}/preview-credentials", json={}), 201)["token"]
            with client(url, member_token) as viewer:
                success(viewer.get("/v1/me"))
                success(new_client.delete(path), 204)
                _error(new_client.get(path), 404)
                assert viewer.get("/v1/me").status_code == 401
