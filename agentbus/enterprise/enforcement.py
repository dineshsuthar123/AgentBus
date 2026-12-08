from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field
from uuid import uuid4

from .audit import append_event, digest_json, lock_organization
from .auth import Principal, require_principal, validate_current
from .models import Identifier, Input, Operation

Actor = Annotated[Principal, Depends(require_principal)]
LIMIT_ADMINS = ("owner", "security_admin", "policy_admin")
LOCKDOWN_ADMINS = ("owner", "security_admin")
MONTH = "date_trunc('month', clock_timestamp() AT TIME ZONE 'UTC')::date"


class LockdownInput(Input):
    enabled: bool
    reason: Annotated[str, Field(min_length=1, max_length=500)]


class BudgetInput(Input):
    project: Identifier | None = None
    environment: Identifier | None = None
    operation: Operation | None = None
    monthly_limit: Annotated[int, Field(gt=0, le=10000000)]
    enabled: bool = True


def reserve_dispatch_budget(conn, agent: dict, operation: str) -> None:
    """Meter matching scopes in ID order while the dispatch authority barrier is held."""
    rows = conn.execute(
        """
        SELECT tenant_id,id,monthly_limit FROM dispatch_budgets
        WHERE enabled AND (project IS NULL OR project = %s) AND (environment IS NULL OR environment = %s)
          AND (operation IS NULL OR operation = %s)
        ORDER BY id
        """,
        (agent["project"], agent["environment"], operation),
    ).fetchall()
    for budget in rows:
        meter = conn.execute(
            f"""
            INSERT INTO dispatch_budget_meter (tenant_id,budget_id,month,used)
            VALUES (%s,%s,{MONTH},1)
            ON CONFLICT (tenant_id,budget_id,month)
            DO UPDATE SET used = dispatch_budget_meter.used + 1
            WHERE dispatch_budget_meter.used < %s RETURNING used
            """,
            (budget["tenant_id"], budget["id"], budget["monthly_limit"]),
        ).fetchone()
        if meter is None:
            raise HTTPException(429, "Action dispatch budget is exhausted")


def create_enforcement_router() -> APIRouter:
    router = APIRouter(prefix="/v1", tags=["Enforcement controls"])

    @router.get("/security/lockdown")
    def get_lockdown(request: Request, actor: Actor):
        actor.require(*LOCKDOWN_ADMINS)
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            return conn.execute(
                "SELECT action_lockdown AS enabled,lockdown_at AS updated_at FROM organizations WHERE id = %s",
                (actor.tenant_id,),
            ).fetchone()

    @router.put("/security/lockdown")
    def set_lockdown(form: LockdownInput, request: Request, actor: Actor):
        actor.require(*LOCKDOWN_ADMINS)
        if not form.reason.strip():
            raise HTTPException(422, "Record a reason for changing lockdown")
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            organization = lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            if organization["action_lockdown"] == form.enabled:
                return {"enabled": form.enabled, "updated_at": organization["lockdown_at"]}
            row = conn.execute(
                """
                UPDATE organizations SET action_lockdown = %s,lockdown_at = clock_timestamp()
                WHERE id = %s RETURNING action_lockdown AS enabled,lockdown_at AS updated_at
                """,
                (form.enabled, actor.tenant_id),
            ).fetchone()
            append_event(conn, actor.tenant_id, actor.id, "security.lockdown.updated", actor.tenant_id,
                         {"enabled": form.enabled, "reason_digest": digest_json(form.reason)})
            return row

    @router.get("/dispatch-budgets")
    def list_budgets(request: Request, actor: Actor):
        actor.require(*LIMIT_ADMINS, "auditor")
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            rows = conn.execute(
                f"""
                SELECT b.id,b.project,b.environment,b.operation,b.monthly_limit,b.enabled,b.updated_at,
                       COALESCE(m.used,0) AS used
                FROM dispatch_budgets b LEFT JOIN dispatch_budget_meter m
                  ON m.tenant_id = b.tenant_id AND m.budget_id = b.id AND m.month = {MONTH}
                ORDER BY b.updated_at DESC,b.id LIMIT 250
                """,
            ).fetchall()
            return {"items": rows}

    @router.put("/dispatch-budgets")
    def write_budget(form: BudgetInput, request: Request, actor: Actor):
        actor.require(*LIMIT_ADMINS)
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            existing = conn.execute(
                """
                SELECT count(*) AS count, count(*) FILTER (WHERE project IS NOT DISTINCT FROM %s
                    AND environment IS NOT DISTINCT FROM %s AND operation IS NOT DISTINCT FROM %s) AS matching
                FROM dispatch_budgets
                """,
                (form.project, form.environment, form.operation),
            ).fetchone()
            if not existing["matching"] and existing["count"] >= 250:
                raise HTTPException(409, "Organization has reached the dispatch budget rule limit")
            row = conn.execute(
                """
                INSERT INTO dispatch_budgets (tenant_id,id,project,environment,operation,monthly_limit,enabled)
                VALUES (%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (tenant_id,project,environment,operation) DO UPDATE
                SET monthly_limit = excluded.monthly_limit,enabled = excluded.enabled,updated_at = clock_timestamp()
                RETURNING id,project,environment,operation,monthly_limit,enabled,updated_at
                """,
                (actor.tenant_id, uuid4().hex, form.project, form.environment, form.operation, form.monthly_limit, form.enabled),
            ).fetchone()
            append_event(conn, actor.tenant_id, actor.id, "policy.dispatch_budget.updated", row["id"], form.model_dump())
            return row

    return router
