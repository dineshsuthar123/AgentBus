from __future__ import annotations

from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import Field

from .audit import append_event, lock_organization
from .auth import Principal, require_principal, validate_current
from .evidence import compliance_package, load_audit_page, siem_events
from .models import Identifier, Input, Label

Actor = Annotated[Principal, Depends(require_principal)]
CASE_WRITE = ("owner", "admin", "security_admin", "operator")
CASE_READ = (*CASE_WRITE, "auditor")
CaseState = Literal["OPEN", "INVESTIGATING", "RESOLVED"]
SIEM_EXPORT_EVENT = "security.siem_export.created"


class SiemExportInput(Input):
    after: Annotated[int, Field(ge=0, le=2**63 - 1)] = 0
    limit: Annotated[int, Field(ge=1, le=250)] = 250


class IncidentInput(Input):
    title: Label
    assignee_id: Identifier | None = None
    alerts: list[Identifier] = Field(default_factory=list, max_length=20)


class IncidentUpdate(Input):
    state: CaseState
    assignee_id: Identifier | None = None


def _assignee(conn, assignee_id: str | None) -> None:
    if assignee_id is not None and conn.execute(
        "SELECT 1 FROM principals WHERE id = %s AND enabled AND role = ANY(%s)",
        (assignee_id, list(CASE_WRITE)),
    ).fetchone() is None:
        raise HTTPException(422, "Assignee must be an enabled incident responder")


def _incident(conn, incident_id: str) -> dict:
    row = conn.execute(
        """
        SELECT id,title,assignee_id,state,created_at,updated_at
        FROM security_incidents WHERE id = %s
        """,
        (incident_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "Incident not found")
    return row


def create_operations_router() -> APIRouter:
    router = APIRouter(prefix="/v1", tags=["Operations"])

    @router.get("/security/incidents")
    def list_incidents(request: Request, actor: Actor, limit: Annotated[int, Query(ge=1, le=250)] = 100):
        actor.require(*CASE_READ)
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            return {"items": conn.execute(
                """
                SELECT id,title,assignee_id,state,created_at,updated_at
                FROM security_incidents ORDER BY updated_at DESC,id DESC LIMIT %s
                """,
                (limit,),
            ).fetchall()}

    @router.post("/security/incidents", status_code=201)
    def create_incident(form: IncidentInput, request: Request, actor: Actor):
        actor.require(*CASE_WRITE)
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            _assignee(conn, form.assignee_id)
            linked = set(form.alerts)
            available = conn.execute("SELECT id FROM security_alerts WHERE id = ANY(%s)", (list(linked),)).fetchall()
            if {row["id"] for row in available} != linked:
                raise HTTPException(404, "An incident alert is unavailable")
            incident_id = uuid4().hex
            conn.execute(
                "INSERT INTO security_incidents (tenant_id,id,title,assignee_id,state) VALUES (%s,%s,%s,%s,'OPEN')",
                (actor.tenant_id, incident_id, form.title, form.assignee_id),
            )
            for alert_id in sorted(linked):
                conn.execute(
                    "INSERT INTO incident_alerts (tenant_id,incident_id,alert_id) VALUES (%s,%s,%s)",
                    (actor.tenant_id, incident_id, alert_id),
                )
            append_event(conn, actor.tenant_id, actor.id, "security.incident.created", incident_id,
                         {"alert_ids": sorted(linked), "assignee_id": form.assignee_id})
            return _incident(conn, incident_id)

    @router.get("/security/incidents/{incident_id}")
    def get_incident(incident_id: Identifier, request: Request, actor: Actor):
        actor.require(*CASE_READ)
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            incident = _incident(conn, incident_id)
            incident["alerts"] = conn.execute(
                """
                SELECT a.id,a.agent_id,a.action_id,a.severity,a.rule,a.state,a.created_at
                FROM incident_alerts i JOIN security_alerts a ON (a.tenant_id,a.id) = (i.tenant_id,i.alert_id)
                WHERE i.incident_id = %s ORDER BY a.created_at,a.id
                """,
                (incident_id,),
            ).fetchall()
            trace_ids = {incident_id} | {value for alert in incident["alerts"] for value in (alert["id"], alert["action_id"])}
            incident["timeline"] = conn.execute(
                """
                SELECT sequence,actor_id,kind,target_id,details,created_at,digest
                FROM audit_events WHERE target_id = ANY(%s) ORDER BY sequence DESC LIMIT 250
                """,
                (list(trace_ids),),
            ).fetchall()
            return incident

    @router.patch("/security/incidents/{incident_id}")
    def update_incident(incident_id: Identifier, form: IncidentUpdate, request: Request, actor: Actor):
        actor.require(*CASE_WRITE)
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            row = _incident(conn, incident_id)
            assignee = form.assignee_id if "assignee_id" in form.model_fields_set else row["assignee_id"]
            if assignee != row["assignee_id"]:
                _assignee(conn, assignee)
            if row["state"] == form.state and row["assignee_id"] == assignee:
                return row
            conn.execute(
                "UPDATE security_incidents SET state = %s,assignee_id = %s,updated_at = clock_timestamp() WHERE id = %s",
                (form.state, assignee, incident_id),
            )
            append_event(conn, actor.tenant_id, actor.id, "security.incident.updated", incident_id,
                         {"state": form.state, "assignee_id": assignee})
            return _incident(conn, incident_id)

    @router.get("/compliance/evidence")
    def export_compliance(
        request: Request, actor: Actor, after: Annotated[int, Query(ge=0, le=2**63 - 1)] = 0,
        limit: Annotated[int, Query(ge=1, le=250)] = 250,
    ):
        actor.require("owner", "security_admin", "auditor")
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            organization = lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            if after > organization["audit_sequence"]:
                raise HTTPException(422, "Audit cursor exceeds the current head")
            page = load_audit_page(conn, organization, after, limit)
            result = compliance_package(page)
            append_event(conn, actor.tenant_id, actor.id, "compliance.evidence_exported", actor.tenant_id,
                         {"after": after, "count": len(page["events"]), "sha256": result["sha256"]})
            return result

    @router.post("/security/siem-export")
    def export_siem(form: SiemExportInput, request: Request, actor: Actor):
        actor.require("owner", "security_admin", "auditor")
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            organization = lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            if form.after > organization["audit_sequence"]:
                raise HTTPException(422, "Audit cursor exceeds the current head")
            page = load_audit_page(conn, organization, form.after, form.limit)
            if not page["integrity_valid"]:
                raise HTTPException(409, "Audit integrity check failed")
            events = page["events"]
            next_after = events[-1]["sequence"] if events else page["after"]
            # An export that only drains its own activity closes the cursor without creating another audit entry.
            if any(event["kind"] != SIEM_EXPORT_EVENT for event in events):
                append_event(conn, actor.tenant_id, actor.id, SIEM_EXPORT_EVENT, actor.tenant_id, {
                    "after": page["after"], "through": next_after, "count": len(events),
                })
            return {
                "version": 1, "events": siem_events(events), "next_after": next_after,
                "head_sequence": page["head_sequence"], "retired_through": page["retired_through"],
            }

    @router.get("/observability/summary")
    def operational_summary(request: Request, actor: Actor):
        actor.require("owner", "admin", "operator", "auditor", "viewer", "security_admin", "policy_admin", "developer", "approver")
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            agents = conn.execute(
                "SELECT count(*) AS total,count(*) FILTER (WHERE enabled) AS enabled FROM agents",
            ).fetchone()
            actions = conn.execute(
                """
                SELECT decision,state,verification_state,count(*) AS count FROM actions
                WHERE created_at >= clock_timestamp() - interval '24 hours'
                GROUP BY 1,2,3 ORDER BY 1,2,3
                """,
            ).fetchall()
            workflows = conn.execute("SELECT status,count(*) AS count FROM runtime_jobs GROUP BY status ORDER BY status").fetchall()
            open_alerts = conn.execute("SELECT count(*) AS count FROM security_alerts WHERE state = 'OPEN'").fetchone()["count"]
            return {"window_hours": 24, "agents": agents, "actions": actions, "workflows": workflows, "open_alerts": open_alerts}

    return router
