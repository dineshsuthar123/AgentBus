from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from psycopg.errors import CheckViolation

from .audit import append_event, lock_organization
from .auth import Principal, require_principal, validate_current
from .commercial import UTC_MONTH, create_commercial_router

Actor = Annotated[Principal, Depends(require_principal)]
PLAN_LIMITS = {"evaluation": (1000, 10), "business": (100000, 1000)}
STATES = ("trial", "active", "suspended", "cancelled")


def _subscription(conn, tenant: str) -> dict | None:
    return conn.execute(
        """
        SELECT plan,state,expires_at,updated_at,seat_limit,
               (state IN ('trial','active') AND (expires_at IS NULL OR expires_at > clock_timestamp())) AS entitled
        FROM enterprise_subscriptions WHERE tenant_id = %s
        """,
        (tenant,),
    ).fetchone()


def configure_subscription(conn, tenant: str, plan: str, state: str, expires_at: datetime | None) -> dict:
    if plan not in PLAN_LIMITS or state not in STATES:
        raise ValueError("Unknown plan or subscription state")
    if (state == "trial" and expires_at is None) or (expires_at is not None and expires_at.utcoffset() is None):
        raise ValueError("Trials require an expiration with an explicit timezone")
    if lock_organization(conn, tenant) is None:
        raise ValueError("Organization not found")
    conn.execute(
        """
        INSERT INTO enterprise_subscriptions (tenant_id,plan,state,expires_at) VALUES (%s,%s,%s,%s)
        ON CONFLICT (tenant_id) DO UPDATE SET plan=excluded.plan,state=excluded.state,
            expires_at=excluded.expires_at,updated_at=clock_timestamp()
        """,
        (tenant, plan, state, expires_at),
    )
    append_event(conn, tenant, "billing-operator", "billing.subscription.configured", tenant, {
        "plan": plan, "state": state, "expires_at": expires_at.isoformat() if expires_at else None,
    })
    return _subscription(conn, tenant)


def is_seat_limit_exceeded(error: Exception) -> bool:
    return isinstance(error, CheckViolation) and error.diag.constraint_name == "enterprise_human_seat_limit"


def require_agent_capacity(conn, tenant: str) -> None:
    account = _subscription(conn, tenant)
    if account is None:
        return
    if not account["entitled"]:
        raise HTTPException(423, "Organization subscription is inactive")
    registered = conn.execute("SELECT count(*) AS count FROM agents").fetchone()["count"]
    if registered >= PLAN_LIMITS[account["plan"]][1]:
        raise HTTPException(429, "Plan agent limit is exhausted")


def meter_dispatch(conn, tenant: str) -> None:
    account = _subscription(conn, tenant)
    if account is not None and not account["entitled"]:
        raise HTTPException(423, "Organization subscription is inactive")
    limit = PLAN_LIMITS[account["plan"]][0] if account else None
    row = conn.execute(
        f"""
        INSERT INTO enterprise_dispatch_meter (tenant_id,month,dispatched) VALUES (%s,{UTC_MONTH},1)
        ON CONFLICT (tenant_id,month) DO UPDATE SET dispatched=enterprise_dispatch_meter.dispatched + 1
        WHERE %s::bigint IS NULL OR enterprise_dispatch_meter.dispatched < %s RETURNING dispatched
        """,
        (tenant, limit, limit),
    ).fetchone()
    if row is None:
        raise HTTPException(429, "Plan dispatch limit is exhausted")


def create_billing_router() -> APIRouter:
    router = APIRouter(prefix="/v1", tags=["Entitlements"])

    @router.get("/billing")
    def billing(request: Request, actor: Actor):
        actor.require("owner", "admin", "auditor")
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            validate_current(conn, actor)
            account = _subscription(conn, actor.tenant_id)
            dispatching, registered = PLAN_LIMITS[account["plan"]] if account else (None, None)
            meter = conn.execute(
                f"SELECT dispatched FROM enterprise_dispatch_meter WHERE month = {UTC_MONTH}",
            ).fetchone()
            agents = conn.execute("SELECT count(*) AS count FROM agents").fetchone()["count"]
            seats = conn.execute(
                "SELECT count(*) AS count FROM principals WHERE tenant_id = %s AND enabled AND role <> 'service_agent'",
                (actor.tenant_id,),
            ).fetchone()["count"]
            seat_limit = account.pop("seat_limit") if account else None
            return {
                "subscription": account,
                "test_invoices_enabled": request.app.state.settings.preview,
                **({"stripe_sandbox_enabled": True}
                   if actor.tenant_id in request.app.state.stripe_sandbox_tenants else {}),
                "seats": {"active_humans": seats, "limit": seat_limit},
                "usage": {"dispatches": meter["dispatched"] if meter else 0, "registered_agents": agents},
                "limits": {"monthly_dispatches": dispatching, "registered_agents": registered},
            }

    router.include_router(create_commercial_router())
    return router
