from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, Security
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.security import HTTPBearer
from psycopg.errors import UniqueViolation

from .audit import append_event, lock_organization
from .auth import Principal, bearer, require_principal, token_digest, unauthorized, validate_current
from .scopes import scope_actor
from .db import TENANT_PATTERN
from .scim_protocol import (
    CORE, GROUP, MAX_PAGE, MESSAGES, SCIM_MEDIA, USER, CredentialInput, GroupInput, Member,
    PatchInput, ResourceId, ScimError, ScimName, ScimValue, SearchInput, UserInput, filter_query, projection,
)
from .scim_storage import apply_patch, create_resource, delete_resource, list_resources, read_resource, update_resource

Actor = Annotated[Principal, Depends(require_principal)]
_CREDENTIAL = re.compile(rf"scim1[.]({TENANT_PATTERN})[.][A-Za-z0-9_-]{{43}}")
_QUERY_LIMIT = 2048


@dataclass(frozen=True)
class Provisioner:
    tenant_id: str
    audit_id: str
    principal: Principal | None = None
    token_id: str | None = None


def _active_provisioning_token(conn, *, token: str | None = None, token_id: str | None = None):
    return conn.execute(
        """
        SELECT k.id
        FROM scim_credentials AS k
        JOIN principals AS p ON p.tenant_id = k.tenant_id AND p.id = k.principal_id
        JOIN organizations AS o ON o.id = k.tenant_id
        WHERE k.revoked_at IS NULL AND k.expires_at > clock_timestamp()
          AND p.enabled AND o.enabled AND p.role IN ('owner', 'security_admin')
          AND NOT EXISTS (
              SELECT 1 FROM principal_resource_scopes s
              WHERE (s.tenant_id,s.principal_id) = (p.tenant_id,p.id)
          )
          AND (k.token_digest = %s OR k.id = %s)
        """, (token_digest(token) if token else None, token_id),
    ).fetchone()


def _provisioner(request: Request, _documented_scheme=Security(HTTPBearer(auto_error=False))) -> Provisioner:
    token = bearer(request)
    match = _CREDENTIAL.fullmatch(token)
    if match:
        tenant = match[1]
        org = request.headers.get("x-syndra-organization")
        if org is not None and org != tenant:
            raise unauthorized()
        with request.app.state.db.transaction(tenant) as conn:
            row = _active_provisioning_token(conn, token=token)
        if not row:
            raise unauthorized()
        return Provisioner(tenant, f"scim-credential.{row['id']}", token_id=row["id"])
    actor = scope_actor(request)
    actor.require("owner", "security_admin")
    if "scim:write" not in actor.scopes and not (request.app.state.settings.preview and actor.credential_id):
        raise ScimError(403, "SCIM provisioning scope required")
    return Provisioner(actor.tenant_id, actor.id, principal=actor)


def _authorize_change(conn, who: Provisioner):
    if lock_organization(conn, who.tenant_id) is None:
        raise unauthorized()
    if who.principal:
        validate_current(conn, who.principal)
    elif not _active_provisioning_token(conn, token_id=who.token_id):
        raise unauthorized()


ScimActor = Annotated[Provisioner, Depends(_provisioner)]


class ScimRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def route(request):
            try:
                return await handler(request)
            except RequestValidationError:
                error = ScimError(400, "Invalid SCIM request body or parameters", "invalidSyntax")
            except UniqueViolation:
                error = ScimError(409, "An attribute value is already in use", "uniqueness")
            except HTTPException as exc:
                error = exc
            attributes = {
                "schemas": [MESSAGES + "Error"], "status": str(error.status_code),
                "detail": error.detail,
            }
            if isinstance(error, ScimError) and error.scim_type:
                attributes["scimType"] = error.scim_type
            return _json(attributes, error.status_code, error.headers)

        return route


def _json(body: dict, status: int = 200, headers: dict | None = None):
    return JSONResponse(body, status_code=status, media_type=SCIM_MEDIA, headers=headers)


def _resource_name(schema: str) -> str:
    return schema.rsplit(":", 1)[1]


def _location(request: Request, schema: str, resource_id: str):
    route_name = "scim_user" if schema == USER else "scim_group"
    return str(request.url_for(route_name, resource_id=resource_id))


def _etag(schema: str, row: dict) -> str:
    revision = row["scim_revision"] if schema == USER else row["revision"]
    return f'W/"{row["id"]}.{revision}"'


def _matches_etag(value: str | None, current: str) -> bool:
    if not value:
        return False
    return any(
        tag == "*" or tag.removeprefix("W/") == current.removeprefix("W/")
        for entry in value.split(",") if (tag := entry.strip())
    )


def _check_version(request: Request, schema: str, row: dict) -> None:
    match = request.headers.get("if-match")
    if match is not None and not _matches_etag(match, _etag(schema, row)):
        raise ScimError(412, "The resource changed since the supplied version")


def _resource(request: Request, schema: str, row: dict) -> dict:
    timestamp = row["scim_updated_at"] if schema == USER else row["updated_at"]
    attributes = {
        "schemas": [schema], "id": row["id"],
        "meta": {
            "resourceType": _resource_name(schema),
            "created": row["created_at"].isoformat(),
            "lastModified": (timestamp or row["created_at"]).isoformat(),
            "location": _location(request, schema, row["id"]),
            "version": _etag(schema, row),
        },
    }
    if schema == USER:
        attributes.update(row["scim_profile"])
        attributes.update(userName=row["scim_user_name"], active=row["enabled"])
        attributes["groups"] = [
            {"type": "direct", "value": value, "$ref": _location(request, GROUP, value)}
            for value in row["links"]
        ]
        external_id = row["scim_external_id"]
    else:
        attributes["displayName"] = row["display_name"]
        attributes["members"] = [
            {"type": "User", "value": value, "$ref": _location(request, USER, value)}
            for value in row["links"]
        ]
        external_id = row["external_id"]
    if external_id is not None:
        attributes["externalId"] = external_id
    return attributes


def _fields(raw: str | list[str] | None) -> tuple[str, ...]:
    if not raw:
        return ()
    fields = raw.split(",") if isinstance(raw, str) else raw
    if len(fields) > 50 or sum(len(field) for field in fields) > _QUERY_LIMIT:
        raise ScimError(400, "Too many requested attributes", "invalidValue")
    return tuple(field.strip() for field in fields if field.strip())


def _resource_response(request: Request, schema: str, row: dict, *, status: int = 200):
    entity = _resource(request, schema, row)
    headers = {"ETag": entity["meta"]["version"], "Location": entity["meta"]["location"]}
    if request.method == "GET" and _matches_etag(request.headers.get("if-none-match"), headers["ETag"]):
        return Response(status_code=304, headers=headers)
    attrs = _fields(request.query_params.get("attributes"))
    excluded = _fields(request.query_params.get("excludedAttributes"))
    return _json(projection(entity, attrs, excluded, schema=schema), status, headers)


def _paginated(request: Request, who: Provisioner, schema: str, form: SearchInput):
    if not 0 <= form.count or form.startIndex > 10001:
        raise ScimError(400, "Pagination is outside the supported bounds", "invalidValue")
    start, count = max(form.startIndex, 1), min(form.count, MAX_PAGE)
    predicate, args, order = filter_query(schema, form.filter, form.sortBy, form.sortOrder)
    attributes = _fields(form.attributes)
    excluded = _fields(form.excludedAttributes)
    if attributes and excluded:
        raise ScimError(400, "Use attributes or excludedAttributes", "invalidValue")
    with request.app.state.db.transaction(who.tenant_id) as conn:
        total, rows = list_resources(conn, schema, predicate, args, order, start, count)
    return _json(_list([
        projection(_resource(request, schema, row), attributes, excluded, schema=schema) for row in rows
    ], total, start))


def _list(entries: list, total: int | None = None, start: int = 1):
    return {
        "schemas": [MESSAGES + "ListResponse"], "totalResults": len(entries) if total is None else total,
        "startIndex": start, "itemsPerPage": len(entries), "Resources": entries,
    }


def _query(
    startIndex: int = 1,
    count: int = 100,
    filter_text: Annotated[str | None, Query(alias="filter", max_length=_QUERY_LIMIT)] = None,
    attributes: Annotated[str | None, Query(max_length=_QUERY_LIMIT)] = None,
    excludedAttributes: Annotated[str | None, Query(max_length=_QUERY_LIMIT)] = None,
    sortBy: Annotated[str | None, Query(max_length=300)] = None,
    sortOrder: Annotated[str | None, Query(max_length=16)] = None,
):
    return SearchInput(
        schemas=[MESSAGES + "SearchRequest"], filter=filter_text, attributes=list(_fields(attributes)),
        excludedAttributes=list(_fields(excludedAttributes)), sortBy=sortBy,
        sortOrder=sortOrder, startIndex=startIndex, count=count,
    )


def _write(request: Request, who: Provisioner, schema: str, form, resource_id: str | None = None):
    with request.app.state.db.transaction(who.tenant_id) as conn:
        _authorize_change(conn, who)
        if resource_id is None:
            row = create_resource(conn, who.tenant_id, who.audit_id, form)
            status = 201
        else:
            previous = read_resource(conn, schema, resource_id)
            _check_version(request, schema, previous)
            if isinstance(form, PatchInput):
                form = apply_patch(conn, schema, previous, form)
            row = update_resource(conn, who.tenant_id, who.audit_id, previous, form)
            status = 200
    return _resource_response(request, schema, row, status=status)


def _register_resource(router: APIRouter, schema: str) -> None:
    path = "/" + _resource_name(schema) + "s"

    @router.get(path, name=f"scim_list_{_resource_name(schema).lower()}")
    def list_collection(request: Request, who: ScimActor, options: Annotated[SearchInput, Depends(_query)]):
        return _paginated(request, who, schema, options)

    @router.post(path + "/.search", name=f"scim_search_{_resource_name(schema).lower()}")
    def search(form: SearchInput, request: Request, who: ScimActor):
        return _paginated(request, who, schema, form)

    @router.get(path + "/{resource_id}", name=f"scim_{_resource_name(schema).lower()}")
    def resource(resource_id: ResourceId, request: Request, who: ScimActor):
        with request.app.state.db.transaction(who.tenant_id) as conn:
            row = read_resource(conn, schema, resource_id)
        return _resource_response(request, schema, row)

    @router.patch(path + "/{resource_id}", name=f"scim_patch_{_resource_name(schema).lower()}")
    def patch(resource_id: ResourceId, form: PatchInput, request: Request, who: ScimActor):
        return _write(request, who, schema, form, resource_id)

    @router.delete(path + "/{resource_id}", status_code=204, name=f"scim_delete_{_resource_name(schema).lower()}")
    def delete(resource_id: ResourceId, request: Request, who: ScimActor):
        with request.app.state.db.transaction(who.tenant_id) as conn:
            _authorize_change(conn, who)
            row = read_resource(conn, schema, resource_id)
            _check_version(request, schema, row)
            delete_resource(conn, who.tenant_id, who.audit_id, schema, row)
        return Response(status_code=204)


def _discovery(request: Request, schema: str) -> dict:
    model = UserInput if schema == USER else GroupInput
    complex_fields = {
        "name": ScimName, "emails": ScimValue, "phoneNumbers": ScimValue,
        "members": Member,
    }

    def attribute(name, kind, *, multi=False, required=False, exact=False, uniqueness="none", mutability="readWrite"):
        value = {
            "name": name, "type": kind, "multiValued": multi, "required": required, "caseExact": exact,
            "mutability": mutability, "returned": "default", "uniqueness": uniqueness,
        }
        if kind == "complex":
            if name == "groups":
                value["subAttributes"] = [
                    attribute("value", "string", exact=True, mutability="readOnly"),
                    attribute("type", "string", mutability="readOnly"),
                    {**attribute("$ref", "reference", mutability="readOnly"), "referenceTypes": ["Group"]},
                ]
            else:
                child = complex_fields[name]
                value["subAttributes"] = [
                    attribute(field, "boolean" if field == "primary" else "string", required=info.is_required(),
                              exact=child is Member and field == "value")
                    for field, info in child.model_fields.items()
                ]
                if child is Member:
                    value["subAttributes"].append(
                        {**attribute("$ref", "reference", mutability="immutable"), "referenceTypes": ["User"]},
                    )
        return value

    fields = [
        attribute(
            name, "complex" if name in complex_fields else ("boolean" if name == "active" else "string"),
            multi=name in complex_fields and name != "name", required=field.is_required(),
            exact=name == "externalId", uniqueness="server" if name == "userName" else "none",
        )
        for name, field in model.model_fields.items() if name != "schemas"
    ]
    if schema == USER:
        fields.append(attribute("groups", "complex", multi=True, mutability="readOnly"))
    return {
        "schemas": [CORE + "Schema"], "id": schema, "name": _resource_name(schema), "attributes": fields,
        "meta": {"resourceType": "Schema", "location": str(request.url_for("scim_schema", schema_id=schema))},
    }


def _resource_type(request: Request, schema: str) -> dict:
    name = _resource_name(schema)
    return {
        "schemas": [CORE + "ResourceType"], "id": name, "name": name, "endpoint": "/" + name + "s",
        "schema": schema, "meta": {"resourceType": "ResourceType", "location": str(request.url_for("scim_type", name=name))},
    }


def _credential_routes() -> APIRouter:
    router = APIRouter(prefix="/v1/directory", tags=["Directory administration"])

    @router.get("/groups")
    def groups(request: Request, actor: Actor):
        actor.require("owner", "security_admin")
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            rows = conn.execute(
                """
                SELECT g.id,g.display_name,g.external_id,g.updated_at,
                       (SELECT count(*) FROM scim_group_members AS m
                        WHERE m.tenant_id = g.tenant_id AND m.group_id = g.id) AS members
                FROM scim_groups AS g ORDER BY lower(g.display_name),g.id LIMIT 200
                """
            ).fetchall()
        return {"items": rows}

    @router.get("/users")
    def users(request: Request, actor: Actor):
        actor.require("owner", "security_admin")
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            rows = conn.execute(
                """
                SELECT id,scim_user_name AS user_name,enabled,
                       COALESCE(scim_updated_at,created_at) AS updated_at
                FROM principals WHERE scim_user_name IS NOT NULL AND scim_deleted_at IS NULL
                ORDER BY lower(scim_user_name),id LIMIT 200
                """
            ).fetchall()
        return {"items": rows}

    @router.get("/credentials")
    def credentials(request: Request, actor: Actor):
        actor.require("owner", "security_admin")
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            rows = conn.execute(
                """
                SELECT id,principal_id,label,created_at,expires_at,revoked_at,
       expires_at <= clock_timestamp() AS expired
                FROM scim_credentials ORDER BY created_at DESC,id LIMIT 200
                """,
            ).fetchall()
        return {"items": rows}

    @router.post("/credentials", status_code=201)
    def provision_credential(form: CredentialInput, request: Request, actor: Actor):
        actor.require("owner", "security_admin")
        value = f"scim1.{actor.tenant_id}.{secrets.token_urlsafe(32)}"
        identifier = uuid4().hex
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            row = conn.execute(
                """
                INSERT INTO scim_credentials (tenant_id,id,principal_id,label,token_digest,expires_at)
                VALUES (%s,%s,%s,%s,%s,clock_timestamp() + make_interval(hours => %s))
                RETURNING id, principal_id, label, created_at, expires_at
                """, (actor.tenant_id, identifier, actor.id, form.label, token_digest(value), form.ttl_hours),
            ).fetchone()
            append_event(conn, actor.tenant_id, actor.id, "identity.scim_credential_created", identifier, {})
        response = {"token": value, **row}
        return JSONResponse(jsonable_encoder(response), status_code=201, headers={"Cache-Control": "no-store"})

    @router.post("/credentials/{credential_id}/revoke", status_code=204)
    @router.delete("/credentials/{credential_id}", status_code=204)
    def revoke_credential(credential_id: ResourceId, request: Request, actor: Actor):
        actor.require("owner", "security_admin")
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            row = conn.execute(
                "UPDATE scim_credentials SET revoked_at = clock_timestamp() "
                "WHERE id = %s AND revoked_at IS NULL RETURNING id", (credential_id,),
            ).fetchone()
            if row is None:
                raise HTTPException(404, "Active provisioning credential not found")
            append_event(conn, actor.tenant_id, actor.id, "identity.scim_credential_revoked", credential_id, {})
        return Response(status_code=204)

    return router


def create_scim_router() -> APIRouter:
    # Keep one factory entry point for the existing control plane integration.
    root = APIRouter()
    router = APIRouter(prefix="/scim/v2", tags=["SCIM provisioning"], route_class=ScimRoute)

    @router.get("/ServiceProviderConfig", name="scim_config")
    def provider_configuration(request: Request, who: ScimActor):
        return _json({
            "schemas": [CORE + "ServiceProviderConfig"], "patch": {"supported": True},
            "bulk": {"supported": False, "maxOperations": 0, "maxPayloadSize": 0},
            "filter": {"supported": True, "maxResults": MAX_PAGE}, "changePassword": {"supported": False},
            "sort": {"supported": True}, "etag": {"supported": True},
            "authenticationSchemes": [{
                "name": "OAuth Bearer Token", "type": "oauthbearertoken", "primary": True,
                "description": "Organization-scoped provisioning credential or OAuth access token",
                "specUri": "https://www.rfc-editor.org/rfc/rfc6750",
            }],
            "meta": {"resourceType": "ServiceProviderConfig", "location": str(request.url_for("scim_config"))},
        })

    @router.get("/Schemas")
    def schemas(request: Request, who: ScimActor):
        return _json(_list([_discovery(request, schema) for schema in (USER, GROUP)]))

    @router.get("/Schemas/{schema_id}", name="scim_schema")
    def schema_detail(schema_id: str, request: Request, who: ScimActor):
        if schema_id not in (USER, GROUP):
            raise ScimError(404, "SCIM schema not found")
        return _json(_discovery(request, schema_id))

    @router.get("/ResourceTypes")
    def resource_types(request: Request, who: ScimActor):
        return _json(_list([_resource_type(request, schema) for schema in (USER, GROUP)]))

    @router.get("/ResourceTypes/{name}", name="scim_type")
    def resource_type(name: str, request: Request, who: ScimActor):
        if name not in {"User", "Group"}:
            raise ScimError(404, "SCIM resource type not found")
        return _json(_resource_type(request, CORE + name))

    @router.post("/Users", status_code=201)
    def create_user(form: UserInput, request: Request, who: ScimActor):
        return _write(request, who, USER, form)

    @router.put("/Users/{resource_id}")
    def replace_user(resource_id: ResourceId, form: UserInput, request: Request, who: ScimActor):
        return _write(request, who, USER, form, resource_id)

    @router.post("/Groups", status_code=201)
    def create_group(form: GroupInput, request: Request, who: ScimActor):
        return _write(request, who, GROUP, form)

    @router.put("/Groups/{resource_id}")
    def replace_group(resource_id: ResourceId, form: GroupInput, request: Request, who: ScimActor):
        return _write(request, who, GROUP, form, resource_id)

    _register_resource(router, USER)
    _register_resource(router, GROUP)
    root.include_router(router)
    root.include_router(_credential_routes())
    return root
