from __future__ import annotations

from fastapi import HTTPException

from .audit import digest_json, verify_events

MAPPING_VERSION = "2026-11-21.1"
MAPPINGS = (
    ("SOC 2 Trust Services Criteria", "CC6 access controls", "https://www.aicpa-cima.com/resources/download/2017-trust-services-criteria-with-revised-points-of-focus-2022",
     ("identity.member_created", "identity.member_disabled", "credential.revoked"), "EXTERNAL_ASSURANCE_REQUIRED"),
    ("ISO/IEC 27001:2022", "Access and security event evidence", "https://www.iso.org/standard/27001",
     ("credential.revoked", "security.alert.opened", "security.incident.created"), "EXTERNAL_ASSURANCE_REQUIRED"),
    ("ISO/IEC 42001:2023", "AI management system operational evidence", "https://www.iso.org/standard/42001",
     ("agent.registered", "policy.published", "action.completed"), "EXTERNAL_ASSURANCE_REQUIRED"),
    ("NIST AI RMF 1.0", "GOVERN and MANAGE evidence", "https://www.nist.gov/itl/ai-risk-management-framework",
     ("policy.published", "action.approval", "security.incident.created"), "MANUAL_REVIEW_REQUIRED"),
    ("OWASP Top 10 for Agentic Applications 2026", "Tool misuse and identity-related security evidence",
     "https://genai.owasp.org/resource/owasp-top-10-for-agentic-applications-for-2026/",
     ("action.submitted", "security.alert.opened", "credential.revoked"), "MANUAL_REVIEW_REQUIRED"),
    ("EU AI Act", "Articles 12 and 14 record-keeping and oversight evidence", "https://eur-lex.europa.eu/eli/reg/2024/1689/oj",
     ("action.approval", "action.dispatch_permitted", "action.completed"), "APPLICABILITY_NOT_ASSESSED"),
)


def load_audit_page(conn, organization: dict, after: int, limit: int) -> dict:
    tenant = organization["id"]
    head = organization["audit_sequence"]
    requested_after = after
    retention = conn.execute(
        """
        SELECT s.retired_through,s.retired_digest,a.receipt FROM audit_retention_state s
        LEFT JOIN audit_retirement_batches b ON b.tenant_id = s.tenant_id AND b.last_sequence = s.retired_through
        LEFT JOIN audit_anchors a ON (a.tenant_id,a.sequence,a.witness_id) = (b.tenant_id,b.last_sequence,b.witness_id)
        WHERE s.tenant_id = %s
        """,
        (tenant,),
    ).fetchone()
    floor = retention["retired_through"] if retention else 0
    if 0 < after < floor:
        raise HTTPException(410, {"message": "Audit cursor has been retired", "retired_through": floor})
    after = max(after, floor)
    if after == floor and floor:
        cursor = {"digest": retention["retired_digest"]}
    else:
        cursor = conn.execute("SELECT digest FROM audit_events WHERE sequence = %s", (after,)).fetchone() if after else None
    previous_digest = cursor["digest"] if cursor else ""
    events = conn.execute(
        "SELECT * FROM audit_events WHERE sequence > %s ORDER BY sequence LIMIT %s",
        (after, limit),
    ).fetchall()
    expected_length = min(limit, head - after)
    complete = len(events) == expected_length
    if complete and after + expected_length == head:
        complete = (events[-1]["digest"] if events else previous_digest) == organization["audit_digest"]
    anchored_boundary = not floor or (
        retention["receipt"] is not None and retention["receipt"].get("tenant_id") == tenant
        and retention["receipt"].get("sequence") == floor
        and retention["receipt"].get("digest") == retention["retired_digest"]
    )
    return {
        "version": 1, "tenant_id": tenant, "after": after, "requested_after": requested_after,
        "retired_through": floor, "retention_anchor": retention["receipt"] if floor else None,
        "previous_digest": previous_digest,
        "head_sequence": head, "head_digest": organization["audit_digest"], "events": events,
        "integrity_valid": complete and anchored_boundary and (after == 0 or cursor is not None)
            and verify_events(events, after=after, previous_digest=previous_digest),
    }


def siem_events(events: list[dict]) -> list[dict]:
    return [
        {
            "@timestamp": event["created_at"],
            "event": {
                "action": event["kind"],
                "dataset": "syndra.audit",
                "hash": event["digest"],
                "id": f"{event['tenant_id']}:{event['sequence']}",
                "kind": "alert" if event["kind"] == "security.alert.opened" else "event",
                "sequence": event["sequence"],
            },
            "organization": {"id": event["tenant_id"]},
            "user": {"id": event["actor_id"]},
            "syndra": {"target_id": event["target_id"], "previous_audit_digest": event["previous_digest"]},
        }
        for event in events
    ]


def compliance_package(page: dict) -> dict:
    items = []
    for framework, reference, source, kinds, review in MAPPINGS:
        relevant = [
            {"sequence": event["sequence"], "kind": event["kind"], "digest": event["digest"]}
            for event in page["events"] if event["kind"] in kinds
        ]
        items.append({
            "framework": framework, "reference": reference, "source_url": source,
            "assessment": review, "applicability": "UNASSESSED",
            "evidence_status": "AUTOMATICALLY_COLLECTED" if relevant and page["integrity_valid"] else "NOT_VERIFIED",
            "event_references": relevant,
        })
    payload = {
        "version": 1, "mapping_version": MAPPING_VERSION, "items": items,
        "audit_cursor": {key: page[key] for key in (
            "tenant_id", "after", "requested_after", "retired_through", "retention_anchor",
            "head_sequence", "head_digest", "previous_digest", "integrity_valid",
        )},
    }
    return {"package": payload, "sha256": digest_json(payload), "integrity": "content-digest-v1"}
