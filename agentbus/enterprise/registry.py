from __future__ import annotations

from uuid import uuid4

from fastapi import HTTPException
from psycopg.types.json import Jsonb

from .actions import agent_row
from .audit import append_event, lock_organization
from .auth import Principal, new_credential, validate_current
from .billing import require_agent_capacity
from .models import AgentInput, AgentPatch

AGENT_ADMIN = ("owner", "admin", "security_admin")


def agent_public(row: dict) -> dict:
    return {key: value for key, value in row.items() if key != "tenant_id"}


def _check_owner(conn, owner_id: str) -> None:
    if conn.execute(
        "SELECT 1 FROM principals WHERE id = %s AND enabled AND role <> 'service_agent'", (owner_id,),
    ).fetchone() is None:
        raise HTTPException(422, "Owner must be an enabled organization member")


def _snapshot(conn, actor: Principal, row: dict, kind: str) -> None:
    columns = ("name", "project", "environment", "framework", "provider", "owner_id", "capabilities", "version", "enabled")
    snapshot = {key: row[key] for key in columns}
    revision = conn.execute(
        """
        INSERT INTO agent_revisions (tenant_id,agent_id,snapshot,actor_id)
        VALUES (%s,%s,%s,%s) RETURNING revision
        """,
        (actor.tenant_id, row["id"], Jsonb(snapshot), actor.id),
    ).fetchone()["revision"]
    append_event(conn, actor.tenant_id, actor.id, kind, row["id"], {"revision": revision, "enabled": row["enabled"]})


def create_agent(db, actor: Principal, request: AgentInput) -> dict:
    actor.require("owner", "admin", "developer")
    owner = request.owner_id or actor.id
    if actor.role == "developer" and owner != actor.id:
        raise HTTPException(403, "Developers can register agents for themselves")
    with db.transaction(actor.tenant_id) as conn:
        lock_organization(conn, actor.tenant_id)
        validate_current(conn, actor)
        _check_owner(conn, owner)
        require_agent_capacity(conn, actor.tenant_id)
        row = conn.execute(
            """
            INSERT INTO agents (tenant_id,id,name,project,environment,framework,provider,owner_id,capabilities,version)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *
            """,
            (actor.tenant_id, uuid4().hex, request.name, request.project, request.environment,
             request.framework, request.provider, owner, Jsonb(request.capabilities), request.version),
        ).fetchone()
        _snapshot(conn, actor, row, "agent.registered")
        return agent_public(row)


def update_agent(db, actor: Principal, agent_id: str, patch: AgentPatch) -> dict:
    actor.require(*AGENT_ADMIN, "developer")
    updates = patch.model_dump(exclude_none=True)
    with db.transaction(actor.tenant_id) as conn:
        lock_organization(conn, actor.tenant_id)
        validate_current(conn, actor)
        old = agent_row(conn, agent_id)
        if actor.role == "developer" and (
            old["owner_id"] != actor.id or set(updates).intersection({"enabled", "owner_id", "capabilities"})
        ):
            raise HTTPException(403, "Agent management requires ownership and administrative permission for access changes")
        changes = {key: value for key, value in updates.items() if value != old[key]}
        if not changes:
            return agent_public(old)
        if "owner_id" in changes:
            _check_owner(conn, changes["owner_id"])
        modified = {**old, **changes}
        row = conn.execute(
            """
            UPDATE agents SET name = %s, owner_id = %s, version = %s, capabilities = %s,
                enabled = %s, updated_at = clock_timestamp() WHERE id = %s RETURNING *
            """,
            (modified["name"], modified["owner_id"], modified["version"], Jsonb(modified["capabilities"]),
             modified["enabled"], agent_id),
        ).fetchone()
        _snapshot(conn, actor, row, "agent.updated")
        return agent_public(row)


def _credential_admin(actor: Principal, agent: dict) -> None:
    if actor.role == "developer" and actor.id == agent["owner_id"]:
        return
    actor.require(*AGENT_ADMIN)


def issue_agent_credential(db, actor: Principal, agent_id: str, ttl: int) -> dict:
    with db.transaction(actor.tenant_id) as conn:
        lock_organization(conn, actor.tenant_id)
        validate_current(conn, actor)
        agent = agent_row(conn, agent_id)
        _credential_admin(actor, agent)
        if not agent["enabled"]:
            raise HTTPException(409, "Agent is disabled")
        principal_id = f"agent.{agent_id}"
        conn.execute(
            "INSERT INTO principals (tenant_id,id,role) VALUES (%s,%s,'service_agent') ON CONFLICT DO NOTHING",
            (actor.tenant_id, principal_id),
        )
        credential = new_credential(conn, actor.tenant_id, principal_id, agent_id, ttl)
        append_event(conn, actor.tenant_id, actor.id, "credential.issued", credential["id"], {"agent_id": agent_id})
        return credential


def revoke_agent_credential(db, actor: Principal, agent_id: str, credential_id: str) -> None:
    with db.transaction(actor.tenant_id) as conn:
        lock_organization(conn, actor.tenant_id)
        validate_current(conn, actor)
        _credential_admin(actor, agent_row(conn, agent_id))
        credential = conn.execute(
            """
            UPDATE credentials SET revoked_at = clock_timestamp()
            WHERE id = %s AND agent_id = %s AND revoked_at IS NULL RETURNING id
            """,
            (credential_id, agent_id),
        ).fetchone()
        if credential is None:
            raise HTTPException(404, "Active credential not found")
        append_event(conn, actor.tenant_id, actor.id, "credential.revoked", credential_id, {"agent_id": agent_id})
