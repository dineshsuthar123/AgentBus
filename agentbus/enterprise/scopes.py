from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from .audit import append_event, lock_organization
from .auth import Principal, require_principal, validate_current
from .models import Identifier, Input

SCOPED_ROLES = ("developer", "approver", "operator", "auditor", "viewer")
SCOPED_ROUTES = frozenset({
    "me", "agents", "agent_detail", "agent_revisions", "list_actions", "action_detail", "receipt",
    "evaluate", "approve", "cancel_action", "list_workload_credentials", "rotate_workload_credential",
})
Actor = Annotated[Principal, Depends(require_principal)]
MAX_SCOPES = 50


class ScopeInput(Input):
    project: Identifier
    environment: Identifier | None = None


class ScopeGrants(Input):
    scopes: list[ScopeInput] = Field(min_length=1, max_length=MAX_SCOPES)


class ScopeItems(BaseModel):
    scopes: list[ScopeInput]


@dataclass(frozen=True)
class ResourceScope:
    project: str
    environment: str | None

    def matches(self, agent: dict) -> bool:
        return self.project == agent["project"] and (
            self.environment is None or self.environment == agent["environment"]
        )


def _canonical(grants: set[ResourceScope]) -> tuple[ResourceScope, ...]:
    return tuple(sorted(grants, key=lambda grant: (grant.project, grant.environment or "")))


def _effective_grants(values: list[ScopeInput]) -> tuple[ResourceScope, ...]:
    project_wide = {value.project for value in values if value.environment is None}
    return _canonical({
        ResourceScope(value.project, value.environment)
        for value in values if value.environment is None or value.project not in project_wide
    })


@dataclass(frozen=True)
class ScopedPrincipal(Principal):
    access_grants: tuple[ResourceScope, ...] = ()

    def public(self) -> dict:
        result = super().public()
        if self.access_grants:
            grants = [asdict(grant) for grant in self.access_grants]
            result.update(scope=grants[0], resource_scopes=grants)
        return result


def configured_scopes(conn, principal_id: str) -> tuple[ResourceScope, ...]:
    rows = conn.execute(
        """
        SELECT project,environment FROM principal_resource_scopes WHERE principal_id = %s
        UNION ALL
        SELECT project,environment FROM principal_additional_resource_scopes WHERE principal_id = %s
        """, (principal_id, principal_id),
    ).fetchall()
    return _canonical({ResourceScope(**row) for row in rows})


def principal_scopes(principal: Principal) -> tuple[ResourceScope, ...]:
    return principal.access_grants if isinstance(principal, ScopedPrincipal) else ()


def validate_scope_current(conn, principal: Principal) -> None:
    if principal.role != "service_agent" and configured_scopes(conn, principal.id) != principal_scopes(principal):
        raise HTTPException(403, "Organization permissions changed. Retry with current permissions")


def bind_resource_scope(conn, principal: Principal) -> Principal:
    grants = configured_scopes(conn, principal.id)
    if not grants and not isinstance(principal, ScopedPrincipal):
        return principal
    fields = asdict(principal)
    fields["access_grants"] = grants
    return ScopedPrincipal(**fields)


def scope_actor(request: Request) -> Principal:
    principal = require_principal(request)
    if principal.role == "service_agent":
        return principal
    with request.app.state.db.transaction(principal.tenant_id) as conn:
        principal = bind_resource_scope(conn, principal)
    route = request.scope.get("route")
    if principal_scopes(principal) and getattr(route, "name", "") not in SCOPED_ROUTES:
        raise HTTPException(403, "This operation requires organization-wide access")
    return principal


def check_agent_scope(conn, principal: Principal, agent: dict) -> None:
    validate_current(conn, principal)
    grants = principal_scopes(principal)
    if grants and not any(grant.matches(agent) for grant in grants):
        raise HTTPException(404, "Resource not found")


def scope_filters(conn, principal: Principal) -> tuple[bool, list[str], list[str | None]]:
    validate_current(conn, principal)
    grants = principal_scopes(principal)
    return not grants, [grant.project for grant in grants], [grant.environment for grant in grants]


def _replace_grants(conn, actor: Principal, principal_id: str, grants: tuple[ResourceScope, ...]) -> dict:
    lock_organization(conn, actor.tenant_id)
    validate_current(conn, actor)
    target = conn.execute("SELECT role FROM principals WHERE id = %s AND enabled", (principal_id,)).fetchone()
    if target is None:
        raise HTTPException(404, "Active organization member not found")
    if target["role"] not in SCOPED_ROLES:
        raise HTTPException(422, "Only developer, approver, operator, auditor and viewer roles can receive a resource scope")
    first, *additional = grants
    row = conn.execute(
        """
        INSERT INTO principal_resource_scopes (tenant_id,principal_id,project,environment)
        VALUES (%s,%s,%s,%s)
        ON CONFLICT (tenant_id,principal_id) DO UPDATE SET project = excluded.project,
            environment = excluded.environment,updated_at = clock_timestamp()
        RETURNING principal_id,project,environment,updated_at
        """, (actor.tenant_id, principal_id, first.project, first.environment),
    ).fetchone()
    conn.execute("DELETE FROM principal_additional_resource_scopes WHERE principal_id = %s", (principal_id,))
    if additional:
        conn.execute(
            """
            INSERT INTO principal_additional_resource_scopes (tenant_id,principal_id,project,environment)
            SELECT %s,%s,s.project,s.environment FROM unnest(%s::text[],%s::text[]) AS s(project,environment)
            """, (actor.tenant_id, principal_id, [grant.project for grant in additional],
                  [grant.environment for grant in additional]),
        )
    return row


def create_scope_router() -> APIRouter:
    router = APIRouter(prefix="/v1/members", tags=["Project access"])

    @router.get("/resource-scopes")
    def list_scopes(request: Request, actor: Actor):
        actor.require("owner", "security_admin", "auditor")
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            validate_current(conn, actor)
            return {"items": conn.execute(
                """
                SELECT a.principal_id,a.project,a.environment,a.updated_at, (
                    SELECT jsonb_agg(jsonb_build_object('project',s.project,'environment',s.environment)
                                     ORDER BY (s.project,s.environment) IS DISTINCT FROM (a.project,a.environment),
                                              s.project,s.environment NULLS FIRST)
                    FROM (
                        SELECT a.project,a.environment
                        UNION ALL
                        SELECT p.project,p.environment FROM principal_additional_resource_scopes p
                        WHERE (p.tenant_id,p.principal_id) = (a.tenant_id,a.principal_id)
                    ) s
                ) AS scopes
                FROM principal_resource_scopes a ORDER BY a.principal_id LIMIT 250
                """,
            ).fetchall()}

    @router.put("/{principal_id}/resource-scope")
    def assign_scope(principal_id: Identifier, form: ScopeInput, request: Request, actor: Actor):
        actor.require("owner")
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            row = _replace_grants(conn, actor, principal_id, _effective_grants([form]))
            append_event(conn, actor.tenant_id, actor.id, "identity.resource_scope.assigned", principal_id, form.model_dump())
            return row

    @router.put("/{principal_id}/resource-scopes", response_model=ScopeItems)
    def assign_scopes(principal_id: Identifier, form: ScopeGrants, request: Request, actor: Actor):
        actor.require("owner")
        grants = _effective_grants(form.scopes)
        values = [asdict(grant) for grant in grants]
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            _replace_grants(conn, actor, principal_id, grants)
            append_event(conn, actor.tenant_id, actor.id, "identity.resource_scopes.assigned", principal_id, {"scopes": values})
            return {"scopes": values}

    @router.delete("/{principal_id}/resource-scope", status_code=204)
    @router.delete("/{principal_id}/resource-scopes", status_code=204)
    def remove_scope(principal_id: Identifier, request: Request, actor: Actor):
        actor.require("owner")
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            row = conn.execute(
                "DELETE FROM principal_resource_scopes WHERE principal_id = %s RETURNING principal_id", (principal_id,),
            ).fetchone()
            if row is None:
                raise HTTPException(404, "Resource scope not found")
            append_event(conn, actor.tenant_id, actor.id, "identity.resource_scope.removed", principal_id, {})
        return Response(status_code=204)

    return router
