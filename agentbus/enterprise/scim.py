from __future__ import annotations

import json
import re
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StringConstraints

from .audit import append_event, lock_organization
from .auth import Principal, require_principal, validate_current
from .models import Identifier

USER = "urn:ietf:params:scim:schemas:core:2.0:User"
PATCH = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
Actor = Annotated[Principal, Depends(require_principal)]
ScimLabel = Annotated[str, StringConstraints(min_length=1, max_length=255, strip_whitespace=True)]


class UserInput(BaseModel):
    schemas: list[str] = Field(min_length=1, max_length=5)
    userName: ScimLabel
    externalId: ScimLabel | None = None
    active: bool = True


class Change(BaseModel):
    op: Literal["replace", "Replace"]
    path: Literal["active"]
    value: bool


class PatchInput(BaseModel):
    schemas: list[Literal[PATCH]] = Field(min_length=1, max_length=1)
    Operations: list[Change] = Field(min_length=1, max_length=1)


def _require(request: Request, actor: Principal) -> None:
    actor.require("owner", "security_admin")
    if "scim:write" not in actor.scopes and not (
        request.app.state.settings.preview and actor.credential_id
    ):
        raise HTTPException(403, "SCIM provisioning scope required")


def _user(row: dict) -> dict:
    result = {
        "id": row["id"], "schemas": [USER], "userName": row["scim_user_name"], "active": row["enabled"],
        "meta": {"resourceType": "User", "created": row["created_at"].isoformat()},
    }
    if row["scim_external_id"] is not None:
        result["externalId"] = row["scim_external_id"]
    return result


def _json(row: dict, status_code: int = 200) -> JSONResponse:
    return JSONResponse(_user(row), status_code=status_code, media_type="application/scim+json")


def create_scim_router() -> APIRouter:
    router = APIRouter(prefix="/scim/v2", tags=["SCIM provisioning"])

    @router.get("/Users")
    def list_users(
        request: Request, actor: Actor, startIndex: Annotated[int, Query(ge=1, le=10001)] = 1,
        count: Annotated[int, Query(ge=0, le=200)] = 100,
        filter_text: Annotated[str | None, Query(alias="filter", max_length=350)] = None,
    ):
        _require(request, actor)
        user_name = None
        if filter_text is not None:
            match = re.fullmatch(r'userName\s+eq\s+("(?:[^"\\]|\\.)*")', filter_text, flags=re.IGNORECASE)
            if match is None:
                raise HTTPException(400, "Only exact userName filtering is supported")
            try:
                user_name = json.loads(match[1])
            except ValueError:
                raise HTTPException(400, "Invalid userName filter") from None
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            predicate = "scim_user_name IS NOT NULL AND (CAST(%s AS text) IS NULL OR scim_user_name = %s)"
            total = conn.execute(
                "SELECT count(*) AS count FROM principals WHERE " + predicate, (user_name, user_name),
            ).fetchone()["count"]
            rows = conn.execute(
                "SELECT * FROM principals WHERE " + predicate + " ORDER BY id LIMIT %s OFFSET %s",
                (user_name, user_name, count, startIndex - 1),
            ).fetchall()
        return JSONResponse({
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:ListResponse"],
            "totalResults": total, "startIndex": startIndex, "itemsPerPage": len(rows), "Resources": [_user(row) for row in rows],
        }, media_type="application/scim+json")

    @router.post("/Users", status_code=201)
    def provision(form: UserInput, request: Request, actor: Actor):
        _require(request, actor)
        if USER not in form.schemas:
            raise HTTPException(422, "Core User schema is required")
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            row = conn.execute(
                """
                INSERT INTO principals (tenant_id,id,role,enabled,scim_user_name,scim_external_id)
                VALUES (%s,%s,'viewer',%s,%s,%s) ON CONFLICT DO NOTHING RETURNING *
                """,
                (actor.tenant_id, f"scim-{uuid4().hex}", form.active, form.userName, form.externalId),
            ).fetchone()
            if row is None:
                raise HTTPException(409, "User name or external ID is already registered")
            append_event(conn, actor.tenant_id, actor.id, "identity.scim_provisioned", row["id"], {})
            return _json(row, 201)

    @router.get("/Users/{member_id}")
    def user(member_id: Identifier, request: Request, actor: Actor):
        _require(request, actor)
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            row = conn.execute("SELECT * FROM principals WHERE id = %s AND scim_user_name IS NOT NULL", (member_id,)).fetchone()
            if row is None:
                raise HTTPException(404, "Provisioned user not found")
            return _json(row)

    def _set_active(member_id: str, request: Request, actor: Principal, active: bool) -> dict:
        _require(request, actor)
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            row = conn.execute(
                "UPDATE principals SET enabled = %s WHERE id = %s AND scim_user_name IS NOT NULL AND role <> 'owner' RETURNING *",
                (active, member_id),
            ).fetchone()
            if row is None:
                raise HTTPException(404, "Provisioned user not found")
            if not active:
                conn.execute(
                    "UPDATE credentials SET revoked_at = clock_timestamp() WHERE principal_id = %s AND revoked_at IS NULL",
                    (member_id,),
                )
            append_event(conn, actor.tenant_id, actor.id, "identity.scim_active_changed", member_id, {"active": active})
            return row

    @router.patch("/Users/{member_id}")
    def update(member_id: Identifier, form: PatchInput, request: Request, actor: Actor):
        return _json(_set_active(member_id, request, actor, form.Operations[0].value))

    @router.delete("/Users/{member_id}", status_code=204)
    def deprovision(member_id: Identifier, request: Request, actor: Actor):
        _set_active(member_id, request, actor, False)
        return Response(status_code=204)

    return router
