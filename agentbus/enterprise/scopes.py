from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from .audit import append_event, lock_organization
from .auth import Principal, require_principal, validate_current
from .models import Identifier, Input

SCOPED_ROLES = ("developer", "approver", "operator", "auditor", "viewer")
SCOPED_ROUTES = frozenset({
    "me", "agents", "agent_detail", "agent_revisions", "list_actions", "action_detail", "receipt",
    "evaluate", "approve", "cancel_action", "list_workload_credentials", "rotate_workload_credential",
})
Actor = Annotated[Principal, Depends(require_principal)]


class ScopeInput(Input):
    project: Identifier
    environment: Identifier | None = None


@dataclass(frozen=True)
class ResourceScope:
    project: str
    environment: str | None

    def matches(self, agent: dict) -> bool:
        return self.project == agent["project"] and (
            self.environment is None or self.environment == agent["environment"]
        )


@dataclass(frozen=True)
class ScopedPrincipal(Principal):
    access_scope: ResourceScope | None = None

    def public(self) -> dict:
        return {**super().public(), "scope": asdict(self.access_scope)} if self.access_scope else super().public()


def configured_scope(conn, principal_id: str) -> ResourceScope | None:
    row = conn.execute(
        "SELECT project,environment FROM principal_resource_scopes WHERE principal_id = %s", (principal_id,),
    ).fetchone()
    return ResourceScope(**row) if row else None


def principal_scope(principal: Principal) -> ResourceScope | None:
    return principal.access_scope if isinstance(principal, ScopedPrincipal) else None


def validate_scope_current(conn, principal: Principal) -> None:
    if principal.role == "service_agent":
        return
    if configured_scope(conn, principal.id) != principal_scope(principal):
        raise HTTPException(403, "Organization permissions changed. Retry with current permissions")


def bind_resource_scope(conn, principal: Principal) -> Principal:
    scope = configured_scope(conn, principal.id)
    if scope is None and not isinstance(principal, ScopedPrincipal):
        return principal
    fields = asdict(principal)
    fields["access_scope"] = scope
    return ScopedPrincipal(**fields)


def scope_actor(request: Request) -> Principal:
    # Keep bearer and browser session validation centralized in the existing dependency.
    principal = require_principal(request)
    if principal.role == "service_agent":
        return principal
    with request.app.state.db.transaction(principal.tenant_id) as conn:
        principal = bind_resource_scope(conn, principal)
    route = request.scope.get("route")
    if principal_scope(principal) is not None and getattr(route, "name", "") not in SCOPED_ROUTES:
        raise HTTPException(403, "This operation requires organization-wide access")
    return principal


def check_agent_scope(conn, principal: Principal, agent: dict) -> None:
    validate_scope_current(conn, principal)
    scope = principal_scope(principal)
    if scope is not None and not scope.matches(agent):
        raise HTTPException(404, "Resource not found")


def scope_filters(conn, principal: Principal) -> tuple[str | None, str | None]:
    validate_scope_current(conn, principal)
    scope = principal_scope(principal)
    return (scope.project, scope.environment) if scope else (None, None)


def create_scope_router() -> APIRouter:
    router = APIRouter(prefix="/v1/members", tags=["Project access"])

    @router.get("/resource-scopes")
    def list_scopes(request: Request, actor: Actor):
        actor.require("owner", "security_admin", "auditor")
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            return {"items": conn.execute(
                "SELECT principal_id,project,environment,updated_at FROM principal_resource_scopes "
                "ORDER BY principal_id LIMIT 250",
            ).fetchall()}

    @router.put("/{principal_id}/resource-scope")
    def assign_scope(principal_id: Identifier, form: ScopeInput, request: Request, actor: Actor):
        actor.require("owner")
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            target = conn.execute(
                "SELECT role FROM principals WHERE id = %s AND enabled", (principal_id,),
            ).fetchone()
            if target is None:
                raise HTTPException(404, "Active organization member not found")
            if target["role"] not in SCOPED_ROLES:
                raise HTTPException(422, "Only developer, approver, operator, auditor and viewer roles can receive a resource scope")
            row = conn.execute(
                """
                INSERT INTO principal_resource_scopes (tenant_id,principal_id,project,environment)
                VALUES (%s,%s,%s,%s)
                ON CONFLICT (tenant_id,principal_id) DO UPDATE SET project = excluded.project,
                    environment = excluded.environment,updated_at = clock_timestamp()
                RETURNING principal_id,project,environment,updated_at
                """,
                (actor.tenant_id, principal_id, form.project, form.environment),
            ).fetchone()
            append_event(conn, actor.tenant_id, actor.id, "identity.resource_scope.assigned", principal_id, form.model_dump())
            return row

    @router.delete("/{principal_id}/resource-scope", status_code=204)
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
