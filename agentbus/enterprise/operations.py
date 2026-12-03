from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from opentelemetry import trace
from opentelemetry.context import Context
from pydantic import BaseModel, Field

from .audit import append_event, lock_organization
from .audit_merkle_store import CHECKPOINT_STATUS_SQL
from .auth import Principal, require_principal, validate_current
from .evidence import compliance_package, load_audit_page, siem_events
from .models import Identifier, Input, Label
from .telemetry import trace_context

Actor = Annotated[Principal, Depends(require_principal)]
CASE_WRITE = ("owner", "admin", "security_admin", "operator")
CASE_READ = (*CASE_WRITE, "auditor")
CaseState = Literal["OPEN", "INVESTIGATING", "RESOLVED"]
SIEM_EXPORT_EVENT = "security.siem_export.created"
ESCALATION_FIELDS = "alert_id,incident_id,escalated_by,escalated_at,audit_sequence,audit_digest,trace_id"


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


class AlertEscalationInput(Input):
    title: Label | None = None
    assignee_id: Identifier | None = None


class IncidentRecord(BaseModel):
    id: str
    title: str
    assignee_id: str | None
    state: CaseState
    created_at: datetime
    updated_at: datetime


class EscalationRecord(BaseModel):
    alert_id: str
    incident_id: str
    escalated_by: str
    escalated_at: datetime
    audit_sequence: int
    audit_digest: str
    trace_id: str | None


class AlertEscalationResult(BaseModel):
    incident: IncidentRecord
    escalation: EscalationRecord


def _assignee(conn, assignee_id: str | None) -> None:
    if assignee_id is not None and conn.execute(
        """
        SELECT 1 FROM principals p WHERE p.id = %s AND p.enabled AND p.role = ANY(%s)
          AND NOT EXISTS (
            SELECT 1 FROM principal_resource_scopes s
            WHERE (s.tenant_id, s.principal_id) = (p.tenant_id, p.id)
          )
        """,
        (assignee_id, list(CASE_WRITE)),
    ).fetchone() is None:
        raise HTTPException(422, "Assignee must be an enabled organization-wide incident responder")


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


def _insert_incident(conn, tenant_id: str, title: str, assignee_id: str | None, alert_ids: list[str]) -> dict:
    incident_id = uuid4().hex
    row = conn.execute(
        """
        INSERT INTO security_incidents (tenant_id,id,title,assignee_id,state)
        VALUES (%s,%s,%s,%s,'OPEN') RETURNING id,title,assignee_id,state,created_at,updated_at
        """,
        (tenant_id, incident_id, title, assignee_id),
    ).fetchone()
    if alert_ids:
        conn.execute(
            """
            INSERT INTO incident_alerts (tenant_id,incident_id,alert_id)
            SELECT %s,%s,linked.id FROM unnest(%s::text[]) AS linked(id)
            """,
            (tenant_id, incident_id, alert_ids),
        )
    return row


def _trace_id(context: Context | None = None) -> str | None:
    span = trace.get_current_span(context).get_span_context()
    return format(span.trace_id, "032x") if span.is_valid else None


def _action_provenance(conn, action_ids: list[str]) -> list[dict]:
    if not action_ids:
        return []
    rows = conn.execute(
        """
        SELECT a.id AS action_id,a.agent_id,a.operation,a.policy_version,a.fingerprint,a.decision,
               a.state,a.verification_state,a.created_at,a.dispatched_at,a.finished_at,r.traceparent
        FROM actions a LEFT JOIN action_reconciliation_outbox r
          ON (r.tenant_id,r.action_id) = (a.tenant_id,a.id)
        WHERE a.id = ANY(%s) ORDER BY a.created_at,a.id
        """,
        (action_ids,),
    ).fetchall()
    for row in rows:
        traceparent = row.pop("traceparent")
        carrier = {"traceparent": traceparent} if traceparent else {}
        row["trace_id"] = _trace_id(trace_context.extract(carrier, context=Context()))
    return rows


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
            alert_ids = sorted(linked)
            incident = _insert_incident(conn, actor.tenant_id, form.title, form.assignee_id, alert_ids)
            append_event(conn, actor.tenant_id, actor.id, "security.incident.created", incident["id"],
                         {"alert_ids": alert_ids, "assignee_id": form.assignee_id})
            return incident

    @router.post(
        "/security/alerts/{alert_id}/escalate", status_code=201, response_model=AlertEscalationResult,
        responses={200: {"model": AlertEscalationResult, "description": "Existing escalation"}},
    )
    def escalate_alert(
        alert_id: Identifier, request: Request, response: Response, actor: Actor,
        form: AlertEscalationInput | None = None,
    ):
        actor.require(*CASE_WRITE)
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            alert = conn.execute(
                "SELECT action_id,agent_id,rule FROM security_alerts WHERE id = %s", (alert_id,),
            ).fetchone()
            if alert is None:
                raise HTTPException(404, "Security alert not found")
            existing = conn.execute(
                f"SELECT {ESCALATION_FIELDS} FROM alert_escalations WHERE alert_id = %s", (alert_id,),
            ).fetchone()
            if existing:
                response.status_code = 200
                return {"incident": _incident(conn, existing["incident_id"]), "escalation": existing}

            form = form or AlertEscalationInput()
            _assignee(conn, form.assignee_id)
            title = form.title or ("Investigate " + alert["rule"].replace("_", " "))[:160].rstrip()
            incident = _insert_incident(conn, actor.tenant_id, title, form.assignee_id, [alert_id])
            trace_id = _trace_id()
            event = append_event(conn, actor.tenant_id, actor.id, "security.alert.escalated", incident["id"], {
                "alert_id": alert_id, "action_id": alert["action_id"], "agent_id": alert["agent_id"],
                "assignee_id": form.assignee_id, "trace_id": trace_id,
            })
            escalation = conn.execute(
                f"""
                INSERT INTO alert_escalations (
                    tenant_id,alert_id,incident_id,escalated_by,escalated_at,audit_sequence,audit_digest,trace_id
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                RETURNING {ESCALATION_FIELDS}
                """,
                (actor.tenant_id, alert_id, incident["id"], actor.id, event["created_at"],
                 event["sequence"], event["digest"], trace_id),
            ).fetchone()
            return {"incident": incident, "escalation": escalation}

    @router.get("/security/alerts/{alert_id}/escalation", response_model=AlertEscalationResult)
    def get_alert_escalation(alert_id: Identifier, request: Request, actor: Actor):
        actor.require(*CASE_READ)
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            validate_current(conn, actor)
            escalation = conn.execute(
                f"SELECT {ESCALATION_FIELDS} FROM alert_escalations WHERE alert_id = %s", (alert_id,),
            ).fetchone()
            if escalation is None:
                raise HTTPException(404, "Alert escalation not found")
            return {"incident": _incident(conn, escalation["incident_id"]), "escalation": escalation}

    @router.get("/security/incidents/{incident_id}")
    def get_incident(incident_id: Identifier, request: Request, actor: Actor):
        actor.require(*CASE_READ)
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            validate_current(conn, actor)
            incident = _incident(conn, incident_id)
            incident["alerts"] = conn.execute(
                """
                SELECT a.id,a.agent_id,a.action_id,a.severity,a.rule,a.state,a.created_at
                FROM incident_alerts i JOIN security_alerts a ON (a.tenant_id,a.id) = (i.tenant_id,i.alert_id)
                WHERE i.incident_id = %s ORDER BY a.created_at,a.id
                """,
                (incident_id,),
            ).fetchall()
            action_ids = {alert["action_id"] for alert in incident["alerts"]}
            timeline_targets = {incident_id} | action_ids | {alert["id"] for alert in incident["alerts"]}
            incident["timeline"] = conn.execute(
                """
                SELECT sequence,actor_id,kind,target_id,details,created_at,digest,previous_digest
                FROM audit_events WHERE target_id = ANY(%s) ORDER BY sequence DESC LIMIT 250
                """,
                (list(timeline_targets),),
            ).fetchall()
            incident["action_provenance"] = _action_provenance(conn, list(action_ids))
            incident["escalation"] = conn.execute(
                f"SELECT {ESCALATION_FIELDS} FROM alert_escalations WHERE incident_id = %s", (incident_id,),
            ).fetchone()
            return incident

    @router.patch("/security/incidents/{incident_id}")
    def update_incident(incident_id: Identifier, form: IncidentUpdate, request: Request, actor: Actor):
        actor.require(*CASE_WRITE)
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            row = _incident(conn, incident_id)
            assignee = row["assignee_id"]
            if "assignee_id" in form.model_fields_set:
                _assignee(conn, form.assignee_id)
                assignee = form.assignee_id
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
            summary = conn.execute(
                f"""
                SELECT
                    (SELECT jsonb_build_object(
                        'total', count(*), 'enabled', count(*) FILTER (WHERE enabled)
                    ) FROM agents WHERE tenant_id = %(tenant)s) AS agents,
                    (SELECT COALESCE(
                        jsonb_agg(to_jsonb(a) ORDER BY a.decision, a.state, a.verification_state), '[]'
                    ) FROM (
                        SELECT decision, state, verification_state, count(*) AS count
                        FROM actions
                        WHERE tenant_id = %(tenant)s AND created_at >= statement_timestamp() - interval '24 hours'
                        GROUP BY 1, 2, 3
                    ) a) AS actions,
                    (SELECT COALESCE(jsonb_agg(to_jsonb(j) ORDER BY j.status), '[]') FROM (
                        SELECT status, count(*) AS count FROM runtime_jobs
                        WHERE tenant_id = %(tenant)s GROUP BY status
                    ) j) AS workflows,
                    (SELECT count(*) FROM security_alerts
                     WHERE tenant_id = %(tenant)s AND state = 'OPEN') AS open_alerts,
                    (SELECT to_jsonb(s) - 'witness_stream' FROM ({CHECKPOINT_STATUS_SQL}) s) AS audit_checkpoint
                """,
                {"tenant": actor.tenant_id},
            ).fetchone()
            if summary["audit_checkpoint"] is None:
                del summary["audit_checkpoint"]
            return {"window_hours": 24, **summary}

    return router
