"""Agent credential inventory and coordinated replacement."""

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from .actions import agent_row
from .audit import append_event, lock_organization
from .auth import Principal, new_credential, validate_current
from .models import CredentialInput, Identifier
from .registry import _credential_admin
from .scopes import check_agent_scope, scope_actor

Actor = Annotated[Principal, Depends(scope_actor)]


class WorkloadCredentialMetadata(BaseModel):
    id: str
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None
    status: Literal["ACTIVE", "EXPIRED", "REVOKED"]


class WorkloadCredentialInventory(BaseModel):
    items: list[WorkloadCredentialMetadata]


class RotatedWorkloadCredential(BaseModel):
    id: str
    token: str
    expires_at: datetime


def _authorized_agent(conn, actor: Principal, agent_id: str) -> dict:
    validate_current(conn, actor)
    agent = agent_row(conn, agent_id)
    check_agent_scope(conn, actor, agent)
    _credential_admin(actor, agent)
    return agent


def create_workload_credential_router() -> APIRouter:
    router = APIRouter(prefix="/v1/agents", tags=["Workload credentials"])

    @router.get("/{agent_id}/credentials")
    def list_workload_credentials(
        agent_id: Identifier, request: Request, actor: Actor,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
    ) -> WorkloadCredentialInventory:
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            _authorized_agent(conn, actor, agent_id)
            rows = conn.execute(
                """
                SELECT id,created_at,expires_at,revoked_at,
                    CASE WHEN revoked_at IS NOT NULL THEN 'REVOKED'
                         WHEN expires_at <= clock_timestamp() THEN 'EXPIRED' ELSE 'ACTIVE' END AS status
                FROM credentials WHERE agent_id=%s
                ORDER BY created_at DESC,id DESC LIMIT %s
                """,
                (agent_id, limit),
            ).fetchall()
        return WorkloadCredentialInventory(items=[WorkloadCredentialMetadata.model_validate(row) for row in rows])

    @router.post("/{agent_id}/credentials/{credential_id}/rotate", status_code=201)
    def rotate_workload_credential(
        agent_id: Identifier, credential_id: Identifier, form: CredentialInput, request: Request, actor: Actor,
    ) -> RotatedWorkloadCredential:
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            agent = _authorized_agent(conn, actor, agent_id)
            if not agent["enabled"]:
                raise HTTPException(409, "Agent is disabled")
            old = conn.execute(
                """
                UPDATE credentials SET revoked_at=clock_timestamp()
                WHERE agent_id=%s AND id=%s AND revoked_at IS NULL AND expires_at > clock_timestamp()
                RETURNING principal_id
                """,
                (agent_id, credential_id),
            ).fetchone()
            if old is None:
                raise HTTPException(404, "Active credential not found")
            new = new_credential(conn, actor.tenant_id, old["principal_id"], agent_id, form.ttl_seconds)
            append_event(conn, actor.tenant_id, actor.id, "credential.rotated", new["id"], {
                "agent_id": agent_id, "retired_credential_id": credential_id,
            })
            return RotatedWorkloadCredential.model_validate(new)

    return router
