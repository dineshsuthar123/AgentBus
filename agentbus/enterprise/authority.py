"""Live authority barriers for transactions that can grant an external action."""

from fastapi import HTTPException

from .audit import lock_organization
from .auth import Principal, unauthorized, validate_current
from .telemetry import measure_phase


def lock_shared_organization(conn, tenant: str) -> dict | None:
    """Keep gate changes out until commit while allowing narrow grants to overlap."""
    with measure_phase("db.authority_shared_lock"):
        return conn.execute(
            """
            SELECT enabled, action_lockdown, monthly_action_limit FROM organizations
            WHERE id = %s FOR KEY SHARE
            """,
            (tenant,),
        ).fetchone()


def live_authority(conn, actor: Principal, *, shared: bool = False) -> dict:
    """Recheck the actor after the organization barrier has been acquired."""
    lock = lock_shared_organization if shared else lock_organization
    organization = lock(conn, actor.tenant_id)
    if organization is None or not organization["enabled"]:
        raise unauthorized()
    validate_current(conn, actor)
    return organization


def dispatch_authority(
    conn, actor: Principal, *, shared: bool = False, detail: str = "Organization action dispatch is locked down",
) -> None:
    """Check live dispatch authority before issuing or consuming a permit."""
    organization = live_authority(conn, actor, shared=shared)
    if organization["action_lockdown"]:
        raise HTTPException(423, detail)


def dispatch_epoch(conn, tenant: str) -> int:
    """Read the current epoch after acquiring the authority barrier."""
    return conn.execute(
        """
        SELECT COALESCE(
            (SELECT dispatch_epoch FROM organization_dispatch_epochs WHERE tenant_id = %s), 0
        ) AS dispatch_epoch
        """,
        (tenant,),
    ).fetchone()["dispatch_epoch"]


def verified_effect_epoch_current(conn, tenant: str, action: str) -> bool:
    """A prepared effect must use the tenant epoch observed when its intent committed."""
    return bool(conn.execute(
        """
        SELECT 1 FROM verified_effect_authority a
        JOIN organizations g ON g.id = a.tenant_id
        LEFT JOIN organization_dispatch_epochs e ON e.tenant_id = a.tenant_id
        WHERE a.tenant_id = %s AND a.action_id = %s AND g.enabled AND NOT g.action_lockdown
          AND a.dispatch_epoch = COALESCE(e.dispatch_epoch, 0)
        """,
        (tenant, action),
    ).fetchone())
