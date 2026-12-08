"""Tenant-scoped audit retention administration and independent checkpoint intake."""

from __future__ import annotations

import os
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from psycopg.types.json import Jsonb
from pydantic import Field, StringConstraints, ValidationError, model_validator

from .audit import append_event, lock_organization, verify_events
from .audit_witness import AnchorReceipt, AuditSequence, WitnessKeys, WitnessRegistry, load_witness_registry, verify_receipt
from .auth import Principal, require_principal, validate_current
from .models import Identifier, Input

Actor = Annotated[Principal, Depends(require_principal)]
PageSize = Annotated[int, Query(ge=1, le=250)]
Offset = Annotated[int, Query(ge=0, le=10000)]
EVIDENCE_READ = ("owner", "security_admin", "auditor")
EVIDENCE_WRITE = ("owner", "security_admin")
BATCH_LIMIT = 1000


class RetentionPolicy(Input):
    retention_days: Annotated[int, Field(strict=True, ge=1, le=36500)] | None


class LegalHold(Input):
    from_sequence: AuditSequence
    through_sequence: AuditSequence | None = None
    case_reference: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]

    @model_validator(mode="after")
    def valid_interval(self):
        if self.through_sequence is not None and self.through_sequence < self.from_sequence:
            raise ValueError("A legal hold must end on or after its first sequence")
        return self


class Retirement(Input):
    through_sequence: AuditSequence
    witness_id: Identifier


def retention_state(conn, tenant: str) -> dict:
    return conn.execute(
        "SELECT retention_days,retired_through,retired_digest FROM audit_retention_state WHERE tenant_id = %s",
        (tenant,),
    ).fetchone() or {"retention_days": None, "retired_through": 0, "retired_digest": ""}


def _candidate(conn, organization: dict, state: dict) -> int | None:
    days, floor = state["retention_days"], state["retired_through"]
    if days is None:
        return None
    tenant = organization["id"]
    archived = conn.execute(
        "SELECT published_size FROM audit_merkle_streams WHERE tenant_id = %s", (tenant,),
    ).fetchone()
    upper = min(organization["audit_sequence"], floor + BATCH_LIMIT)
    if archived is not None:
        upper = min(upper, archived["published_size"])
    held = conn.execute(
        """
        SELECT min(from_sequence) AS first_held FROM audit_legal_holds
        WHERE tenant_id = %s AND released_at IS NULL
          AND (through_sequence IS NULL OR through_sequence > %s)
        """,
        (tenant, floor),
    ).fetchone()["first_held"]
    if held is not None:
        upper = min(upper, held - 1)
    if upper <= floor:
        return None
    fresh = conn.execute(
        """
        SELECT min(sequence) AS first_fresh FROM audit_events
        WHERE tenant_id = %s AND sequence > %s AND sequence <= %s
          AND created_at >= clock_timestamp() - make_interval(days => %s)
        """,
        (tenant, floor, upper, days),
    ).fetchone()["first_fresh"]
    if fresh is not None:
        upper = fresh - 1
    return upper if upper > floor else None


def _local_digest(conn, tenant: str, sequence: int) -> str | None:
    row = conn.execute(
        "SELECT digest FROM audit_events WHERE tenant_id = %s AND sequence = %s",
        (tenant, sequence),
    ).fetchone()
    if row is not None:
        return row["digest"]
    row = conn.execute(
        "SELECT retired_digest FROM audit_retention_state WHERE tenant_id = %s AND retired_through = %s",
        (tenant, sequence),
    ).fetchone()
    return row["retired_digest"] if row else None


def _anchor(conn, tenant: str, sequence: int, witness: str) -> dict | None:
    return conn.execute(
        "SELECT * FROM audit_anchors WHERE tenant_id = %s AND sequence = %s AND witness_id = %s",
        (tenant, sequence, witness),
    ).fetchone()


def create_retention_router(witness_keys: WitnessKeys | None = None) -> APIRouter:
    registry = (
        load_witness_registry(os.getenv("SYNDRA_ENTERPRISE_WITNESS_KEYS_FILE"))
        if witness_keys is None else WitnessRegistry.from_keys(witness_keys)
    )
    keys = registry.verification_keys
    router = APIRouter(prefix="/v1/audit", tags=["Audit retention and anchoring"])

    @router.get("/retention")
    def get_retention(request: Request, actor: Actor):
        actor.require(*EVIDENCE_READ)
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            organization = lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            state = retention_state(conn, actor.tenant_id)
            return {
                **state,
                "head_sequence": organization["audit_sequence"],
                "candidate_sequence": _candidate(conn, organization, state),
                "witnesses": sorted(keys.get(actor.tenant_id, {})),
            }

    @router.put("/retention")
    def set_retention(form: RetentionPolicy, request: Request, actor: Actor):
        actor.require("owner")
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            previous = retention_state(conn, actor.tenant_id)
            if previous["retention_days"] == form.retention_days:
                return previous
            conn.execute(
                """
                INSERT INTO audit_retention_state (tenant_id,retention_days) VALUES (%s,%s)
                ON CONFLICT (tenant_id) DO UPDATE SET retention_days = excluded.retention_days
                """,
                (actor.tenant_id, form.retention_days),
            )
            append_event(conn, actor.tenant_id, actor.id, "audit.retention_changed", actor.tenant_id, {
                "previous_days": previous["retention_days"], "retention_days": form.retention_days,
            })
            return retention_state(conn, actor.tenant_id)

    @router.get("/holds")
    def list_holds(request: Request, actor: Actor, limit: PageSize = 100, offset: Offset = 0):
        actor.require(*EVIDENCE_READ)
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            return {"items": conn.execute(
                """
                SELECT * FROM audit_legal_holds WHERE tenant_id = %s
                ORDER BY created_at DESC,id LIMIT %s OFFSET %s
                """,
                (actor.tenant_id, limit, offset),
            ).fetchall()}

    @router.post("/holds", status_code=201)
    def create_hold(form: LegalHold, request: Request, actor: Actor):
        actor.require(*EVIDENCE_WRITE)
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            organization = lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            state = retention_state(conn, actor.tenant_id)
            if form.from_sequence <= state["retired_through"]:
                raise HTTPException(410, "A legal hold cannot restore retired audit evidence")
            if form.from_sequence > organization["audit_sequence"] + 1:
                raise HTTPException(422, "Hold must begin at an existing event or the next audit sequence")
            row = conn.execute(
                """
                INSERT INTO audit_legal_holds (tenant_id,id,from_sequence,through_sequence,case_reference,created_by)
                VALUES (%s,%s,%s,%s,%s,%s) RETURNING *
                """,
                (actor.tenant_id, uuid4().hex, form.from_sequence, form.through_sequence, form.case_reference, actor.id),
            ).fetchone()
            append_event(conn, actor.tenant_id, actor.id, "audit.hold_created", row["id"], form.model_dump())
            return row

    @router.post("/holds/{hold_id}/release")
    def release_hold(hold_id: Identifier, request: Request, actor: Actor):
        actor.require(*EVIDENCE_WRITE)
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            before = conn.execute(
                "SELECT * FROM audit_legal_holds WHERE tenant_id = %s AND id = %s",
                (actor.tenant_id, hold_id),
            ).fetchone()
            if before is None:
                raise HTTPException(404, "Audit legal hold not found")
            if before["released_at"] is not None:
                return before
            row = conn.execute(
                """
                UPDATE audit_legal_holds SET released_by = %s,released_at = clock_timestamp()
                WHERE tenant_id = %s AND id = %s RETURNING *
                """,
                (actor.id, actor.tenant_id, hold_id),
            ).fetchone()
            append_event(conn, actor.tenant_id, actor.id, "audit.hold_released", hold_id, {})
            return row

    @router.get("/anchor-challenge")
    def challenge(
        request: Request, actor: Actor, sequence: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
    ):
        actor.require(*EVIDENCE_READ)
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            organization = lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            state = retention_state(conn, actor.tenant_id)
            if sequence is None:
                sequence = _candidate(conn, organization, state) or organization["audit_sequence"]
            digest = _local_digest(conn, actor.tenant_id, sequence) if sequence else None
            if digest is None:
                raise HTTPException(404, "Live or retained-boundary audit checkpoint not found")
            return {"version": 1, "tenant_id": actor.tenant_id, "sequence": sequence, "digest": digest}

    @router.get("/anchors")
    def list_anchors(request: Request, actor: Actor, limit: PageSize = 100, offset: Offset = 0):
        actor.require(*EVIDENCE_READ)
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            return {"items": conn.execute(
                """
                SELECT sequence,digest,witness_id,registered_at,receipt FROM audit_anchors
                WHERE tenant_id = %s ORDER BY sequence DESC,witness_id LIMIT %s OFFSET %s
                """,
                (actor.tenant_id, limit, offset),
            ).fetchall()}

    @router.post("/anchors", status_code=201)
    def register_anchor(form: AnchorReceipt, request: Request, actor: Actor):
        actor.require(*EVIDENCE_WRITE)
        if form.tenant_id != actor.tenant_id or not verify_receipt(form, keys):
            raise HTTPException(422, "Invalid or untrusted audit witness receipt")
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            existing = _anchor(conn, actor.tenant_id, form.sequence, form.witness_id)
            receipt = form.model_dump(mode="json")
            if existing is not None:
                if existing["receipt"] == receipt:
                    return existing
                raise HTTPException(409, "This witness checkpoint already has a different receipt")
            registered_key = registry.registrations[(actor.tenant_id, form.witness_id)]
            if registered_key.status != "active":
                raise HTTPException(422, "Only the active witness key can register a new checkpoint")
            if _local_digest(conn, actor.tenant_id, form.sequence) != form.digest:
                raise HTTPException(409, "Witness checkpoint does not match the local audit chain")
            previous = conn.execute(
                """
                SELECT sequence,digest FROM audit_anchors WHERE tenant_id = %s AND witness_id = ANY(%s)
                ORDER BY sequence DESC LIMIT 1
                """,
                (actor.tenant_id, [entry.witness_id for entry in registry.members(registered_key)]),
            ).fetchone()
            if previous and (previous["sequence"], previous["digest"]) != (form.previous_sequence, form.previous_digest):
                raise HTTPException(409, "Witness checkpoint must extend the last registered receipt")
            if not previous and form.previous_sequence is not None and _local_digest(
                conn, actor.tenant_id, form.previous_sequence,
            ) != form.previous_digest:
                raise HTTPException(409, "Previous witness checkpoint is unavailable for verification")
            row = conn.execute(
                """
                INSERT INTO audit_anchors (tenant_id,sequence,digest,witness_id,receipt,registered_by)
                VALUES (%s,%s,%s,%s,%s,%s) RETURNING *
                """,
                (actor.tenant_id, form.sequence, form.digest, form.witness_id, Jsonb(receipt), actor.id),
            ).fetchone()
            append_event(conn, actor.tenant_id, actor.id, "audit.anchor_registered", str(form.sequence), {
                "witness_id": form.witness_id, "digest": form.digest,
            })
            return row

    @router.post("/retention/sweep")
    def sweep(form: Retirement, request: Request, actor: Actor):
        actor.require("owner")
        tenant = actor.tenant_id
        with request.app.state.db.transaction(tenant) as conn:
            organization = lock_organization(conn, tenant)
            validate_current(conn, actor)
            state = retention_state(conn, tenant)
            floor = state["retired_through"]
            if form.through_sequence <= floor:
                retired = conn.execute(
                    """
                    SELECT 1 FROM audit_retirement_batches WHERE tenant_id = %s AND last_sequence = %s
                    AND witness_id = %s
                    """,
                    (tenant, form.through_sequence, form.witness_id),
                ).fetchone()
                if retired:
                    return {**state, "deleted": 0}
            candidate = _candidate(conn, organization, state)
            if candidate is None or not floor < form.through_sequence <= candidate:
                raise HTTPException(409, "Requested audit prefix is held, unexpired, already retired, or outside the batch limit")
            anchor = _anchor(conn, tenant, form.through_sequence, form.witness_id)
            if anchor is None:
                raise HTTPException(409, "Register a trusted audit witness receipt for this sequence before retiring it")
            try:
                receipt = AnchorReceipt.model_validate(anchor["receipt"])
            except ValidationError as exc:
                raise HTTPException(409, "Registered audit witness receipt is malformed") from exc
            if (receipt.tenant_id, receipt.sequence, receipt.witness_id, receipt.digest) != (
                tenant, form.through_sequence, form.witness_id, anchor["digest"],
            ) or not verify_receipt(receipt, keys):
                raise HTTPException(409, "Registered audit witness receipt failed verification")
            events = conn.execute(
                """
                SELECT * FROM audit_events WHERE tenant_id = %s AND sequence > %s AND sequence <= %s
                ORDER BY sequence
                """,
                (tenant, floor, form.through_sequence),
            ).fetchall()
            if len(events) != form.through_sequence - floor or events[-1]["digest"] != receipt.digest or not verify_events(
                events, after=floor, previous_digest=state["retired_digest"],
            ):
                raise HTTPException(409, "Requested audit prefix failed chain verification")
            count = conn.execute(
                "SELECT retire_audit_prefix(%s,%s,%s,%s) AS deleted",
                (form.through_sequence, receipt.digest, receipt.witness_id, actor.id),
            ).fetchone()["deleted"]
            append_event(conn, tenant, actor.id, "audit.prefix_retired", str(form.through_sequence), {
                "witness_id": receipt.witness_id, "digest": receipt.digest, "first_sequence": floor + 1, "deleted": count,
            })
            return {**retention_state(conn, tenant), "deleted": count}

    return router
