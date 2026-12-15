from __future__ import annotations

import json
import secrets
import uuid
from dataclasses import dataclass
from typing import Any, Protocol

from fastapi import HTTPException
from opentelemetry import trace
from psycopg import Connection

from psycopg.types.json import Jsonb

from ..actions import ActionService
from ..audit import append_event, lock_organization
from ..auth import Principal, validate_current
from ..db import Database
from ..effects import EffectProbe
from ..model_broker.models import LOCAL_DISPATCH_DEADLINE, PROVIDER_TIMEOUT
from ..model_broker.providers import ProviderResult
from ..model_broker.store import ModelBroker
from ..models import CounterInput
from ..telemetry import trace_context
from .model_steps import PreparedModel
from .models import JobSubmission, RuntimeSettings, canonical_bytes, digest
from .workflow_models import ACTION_RESERVATIONS, COUNTER_HANDLER, MODEL_HANDLER, VERIFIED_EFFECT_HANDLER, WORKFLOW_START_ROLES
from .workflow_state import cancel_pending, prerequisite_results, settle_workflow, stop_ineligible_workflows

JOB_COLUMNS = """
    id, kind, status, priority, attempt, fence, available_at, created_at,
    updated_at, lease_expires_at, cancel_requested, result, error_code, workflow_run_id
"""
LIVE_WORKFLOW_APPROVAL = """
    j.workflow_approval_role IS NULL OR EXISTS (
        SELECT 1 FROM runtime_workflow_approvals a
        JOIN principals p ON p.tenant_id = a.tenant_id AND p.id = a.approver_id
        WHERE a.tenant_id = j.tenant_id AND a.job_id = j.id
            AND a.fingerprint = j.workflow_approval_hash AND a.decision = 'approve'
            AND p.enabled AND p.role = j.workflow_approval_role AND p.id <> j.requester_id
            AND NOT EXISTS (
                SELECT 1 FROM principal_resource_scopes s
                WHERE s.tenant_id = p.tenant_id AND s.principal_id = p.id
            )
    )
"""
tracer = trace.get_tracer("syndra.enterprise.runtime")


class RuntimeErrorResponse(Exception):
    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class Claim:
    tenant_id: str
    job_id: str
    worker_id: str
    fence: int
    kind: str
    payload: dict[str, Any]
    traceparent: str | None = None
    workflow_run_id: str | None = None
    workflow_step: str | None = None
    queue_age: float = 0


class JobAdmission(Protocol):
    def __call__(self, connection: Connection, job: dict[str, Any], *, created: bool) -> None: ...


class RuntimeStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    @staticmethod
    def _settings(conn, tenant_id: str) -> dict[str, Any]:
        return conn.execute(
            "SELECT paused, max_queued, max_running FROM runtime_settings WHERE tenant_id = %s",
            (tenant_id,),
        ).fetchone() or {"paused": False, "max_queued": 100, "max_running": 2}

    def settings(self, tenant_id: str) -> dict[str, Any]:
        with self.db.transaction(tenant_id) as conn:
            return self._settings(conn, tenant_id)

    def reserve_queue(self, conn, tenant_id: str, count: int) -> None:
        settings = self._settings(conn, tenant_id)
        if settings["paused"]:
            raise RuntimeErrorResponse(409, "RUNTIME_PAUSED")
        queued = conn.execute(
            "SELECT count(*) AS total FROM runtime_jobs WHERE tenant_id = %s AND status = 'queued'",
            (tenant_id,),
        ).fetchone()["total"]
        if queued + count > settings["max_queued"]:
            raise RuntimeErrorResponse(429, "RUNTIME_QUEUE_FULL")

    def configure(self, actor: Principal, settings: RuntimeSettings) -> dict[str, Any]:
        tenant_id = actor.tenant_id
        with self.db.transaction(tenant_id) as conn:
            lock_organization(conn, tenant_id)
            validate_current(conn, actor)
            row = conn.execute(
                """
                INSERT INTO runtime_settings (tenant_id, paused, max_queued, max_running)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (tenant_id) DO UPDATE SET paused = EXCLUDED.paused,
                    max_queued = EXCLUDED.max_queued, max_running = EXCLUDED.max_running
                RETURNING paused, max_queued, max_running
                """,
                (tenant_id, settings.paused, settings.max_queued, settings.max_running),
            ).fetchone()
            append_event(conn, tenant_id, actor.id, "runtime.settings.updated", tenant_id, row)
            return row

    def submit(
        self, actor: Principal, job: JobSubmission, *, on_admitted: JobAdmission | None = None,
    ) -> dict[str, Any]:
        if on_admitted is None and job.idempotency_key.startswith("a2a:"):
            raise RuntimeErrorResponse(422, "RESERVED_JOB_IDEMPOTENCY_NAMESPACE")
        tenant_id = actor.tenant_id
        values = job.model_dump(exclude={"idempotency_key"}, mode="json")
        input_hash = digest(values)
        carrier: dict[str, str] = {}
        trace_context.inject(carrier)
        with self.db.transaction(tenant_id) as conn:
            lock_organization(conn, tenant_id)
            validate_current(conn, actor)
            existing = conn.execute(
                f"""
                SELECT {JOB_COLUMNS}, input_hash FROM runtime_jobs
                WHERE tenant_id = %s AND requester_id = %s AND idempotency_key = %s
                    AND workflow_run_id IS NULL
                """,
                (tenant_id, actor.id, job.idempotency_key),
            ).fetchone()
            if existing:
                if existing.pop("input_hash") != input_hash:
                    raise RuntimeErrorResponse(409, "JOB_IDEMPOTENCY_CONFLICT")
                if on_admitted is not None:
                    on_admitted(conn, existing, created=False)
                return existing
            self.reserve_queue(conn, tenant_id, 1)
            row = conn.execute(
                f"""
                INSERT INTO runtime_jobs (
                    tenant_id, id, requester_id, kind, payload, input_hash,
                    idempotency_key, priority, max_attempts, traceparent
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING {JOB_COLUMNS}
                """,
                (
                    tenant_id, uuid.uuid4().hex, actor.id, job.kind,
                    canonical_bytes(values["payload"]).decode("utf-8"), input_hash,
                    job.idempotency_key, job.priority, job.max_attempts, carrier.get("traceparent"),
                ),
            ).fetchone()
            append_event(
                conn, tenant_id, actor.id, "runtime.job.queued", row["id"], {"kind": job.kind}
            )
            if on_admitted is not None:
                on_admitted(conn, row, created=True)
            return row

    def list_jobs(
        self, tenant_id: str, requester_id: str | None, limit: int, offset: int
    ) -> list[dict[str, Any]]:
        with self.db.transaction(tenant_id) as conn:
            return conn.execute(
                f"""
                SELECT {JOB_COLUMNS} FROM runtime_jobs
                WHERE tenant_id = %s AND (%s::text IS NULL OR requester_id = %s)
                ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s
                """,
                (tenant_id, requester_id, requester_id, limit, offset),
            ).fetchall()

    @staticmethod
    def _find_job(conn, tenant_id: str, job_id: str, requester_id: str | None, *, lock=False):
        # The lock clause is chosen by server code and never supplied by the caller.
        lock_clause = "FOR UPDATE" if lock else ""
        row = conn.execute(
            f"""
            SELECT {JOB_COLUMNS}, requester_id, effect_started FROM runtime_jobs
            WHERE tenant_id = %s AND id = %s AND (%s::text IS NULL OR requester_id = %s)
            {lock_clause}
            """,
            (tenant_id, job_id, requester_id, requester_id),
        ).fetchone()
        if row is None:
            raise RuntimeErrorResponse(404, "JOB_NOT_FOUND")
        return row

    def get(self, tenant_id: str, job_id: str, requester_id: str | None) -> dict[str, Any]:
        with self.db.transaction(tenant_id) as conn:
            row = self._find_job(conn, tenant_id, job_id, requester_id)
            row["attempts"] = conn.execute(
                """
                SELECT attempt, fence, worker_id, status, effect_started, error_code, finished_at
                FROM runtime_attempts WHERE tenant_id = %s AND job_id = %s ORDER BY attempt
                """,
                (tenant_id, job_id),
            ).fetchall()
            return row

    def cancel(
        self, actor: Principal, job_id: str, requester_id: str | None
    ) -> dict[str, Any]:
        tenant_id = actor.tenant_id
        with self.db.transaction(tenant_id) as conn:
            lock_organization(conn, tenant_id)
            validate_current(conn, actor)
            row = self._find_job(conn, tenant_id, job_id, requester_id, lock=True)
            if row["workflow_run_id"] is not None:
                raise RuntimeErrorResponse(409, "CANCEL_WORKFLOW_RUN")
            if row["cancel_requested"] or row["status"] == "cancelled":
                return row
            if row["status"] not in {"queued", "running"}:
                raise RuntimeErrorResponse(409, "JOB_ALREADY_TERMINAL")
            status = "cancelled" if row["status"] == "queued" else "running"
            append_event(
                conn, tenant_id, actor.id, f"runtime.job.{'cancelled' if status == 'cancelled' else 'cancel_requested'}",
                job_id, {},
            )
            return conn.execute(
                f"""
                UPDATE runtime_jobs SET cancel_requested = true, status = %s, updated_at = clock_timestamp()
                WHERE tenant_id = %s AND id = %s RETURNING {JOB_COLUMNS}
                """,
                (status, tenant_id, job_id),
            ).fetchone()

    def register_worker(self, tenant_id: str, worker_id: str, pool: str) -> None:
        with self.db.transaction(tenant_id) as conn:
            conn.execute(
                """
                INSERT INTO runtime_workers (tenant_id, id, pool)
                SELECT id, %s, %s FROM organizations WHERE id = %s AND enabled
                ON CONFLICT (tenant_id, id) DO UPDATE SET last_seen_at = clock_timestamp()
                """,
                (worker_id, pool, tenant_id),
            )

    def claim(
        self, tenant_id: str, worker_id: str, lease_seconds: int, *, pool: str = "default",
        supported_kinds: tuple[str, ...] | None = None,
    ) -> Claim | None:
        if not 1 <= lease_seconds <= 300:
            raise ValueError("lease duration must be between 1 and 300 seconds")
        with self.db.transaction(tenant_id) as conn:
            # Negative hint only. Even a paused workflow or a different pool's
            # expired lease may need settlement. A concurrent enqueue after this
            # snapshot is discovered on notification or the next bounded poll.
            pending = conn.execute(
                """
                SELECT EXISTS (
                    SELECT 1 FROM runtime_jobs WHERE tenant_id = %s AND status IN ('queued', 'running')
                ) OR EXISTS (
                    SELECT 1 FROM runtime_workflow_runs
                    WHERE tenant_id = %s AND status = 'running' AND NOT cancel_requested
                ) AS pending
                """,
                (tenant_id, tenant_id),
            ).fetchone()
            if not pending["pending"]:
                return None
            organization = lock_organization(conn, tenant_id)
            if organization is None:
                return None
            stop_ineligible_workflows(conn, tenant_id, worker_id)
            expired = conn.execute(
                """
                SELECT * FROM runtime_jobs WHERE tenant_id = %s AND status = 'running'
                AND lease_expires_at <= clock_timestamp()
                ORDER BY lease_expires_at LIMIT 32 FOR UPDATE SKIP LOCKED
                """,
                (tenant_id,),
            ).fetchall()
            for row in expired:
                if row["kind"] == COUNTER_HANDLER and row["effect_started"]:
                    self._recover_counter_job(conn, row)
                elif row["kind"] == VERIFIED_EFFECT_HANDLER and row["effect_started"]:
                    self._settle_verified_effect(conn, row)
                elif row["kind"] == MODEL_HANDLER and row["effect_started"]:
                    self._settle_model_effect(conn, row)
                else:
                    self._settle(conn, row, "failed", "WORKER_LEASE_EXPIRED", retryable=True)
            if not organization["enabled"]:
                return None
            row = conn.execute(
                f"""
                WITH capacity AS (
                    SELECT
                        NOT COALESCE(s.paused, false)
                        AND (SELECT count(*) FROM runtime_jobs active
                             WHERE active.tenant_id = %s AND active.status = 'running')
                            < COALESCE(s.max_running, 2) AS available
                    FROM (VALUES (%s::text)) AS tenant(id)
                    LEFT JOIN runtime_settings s ON s.tenant_id = tenant.id
                ), next_job AS (
                    SELECT j.tenant_id, j.id FROM runtime_jobs j
                    WHERE j.tenant_id = %s AND j.worker_pool = %s AND j.status = 'queued'
                        AND (SELECT available FROM capacity)
                        AND (%s::text[] IS NULL OR j.kind = ANY(%s))
                        AND j.available_at <= clock_timestamp()
                        AND (j.workflow_run_id IS NULL OR EXISTS (
                            SELECT 1 FROM runtime_workflow_runs r
                            JOIN principals requester ON requester.tenant_id = r.tenant_id
                                AND requester.id = r.requester_id
                            LEFT JOIN agents workload ON workload.tenant_id = r.tenant_id
                                AND workload.id = r.requester_agent_id
                            LEFT JOIN principal_resource_scopes access ON access.tenant_id = r.tenant_id
                                AND access.principal_id = requester.id
                            WHERE r.tenant_id = j.tenant_id AND r.id = j.workflow_run_id
                                AND r.status = 'running' AND NOT r.paused AND NOT r.cancel_requested
                                AND r.deadline_at > clock_timestamp()
                                AND requester.enabled AND requester.role = ANY(%s)
                                AND ((requester.role = 'service_agent' AND workload.enabled)
                                    OR (requester.role <> 'service_agent' AND r.requester_agent_id IS NULL))
                                AND access.principal_id IS NULL
                        ))
                        AND NOT EXISTS (
                            SELECT 1 FROM runtime_workflow_dependencies d
                            JOIN runtime_jobs parent ON parent.tenant_id = d.tenant_id
                                AND parent.id = d.prerequisite_job_id
                            WHERE d.tenant_id = j.tenant_id AND d.job_id = j.id AND parent.status <> 'succeeded'
                        )
                        AND ({LIVE_WORKFLOW_APPROVAL})
                    ORDER BY j.priority DESC, j.available_at, j.id
                    LIMIT 1 FOR UPDATE OF j SKIP LOCKED
                )
                UPDATE runtime_jobs j SET status = 'running', attempt = attempt + 1, fence = fence + 1,
                    worker_id = %s, lease_expires_at = clock_timestamp() + make_interval(secs => %s),
                    heartbeat_at = clock_timestamp(), updated_at = clock_timestamp()
                FROM next_job n WHERE j.tenant_id = n.tenant_id AND j.id = n.id
                RETURNING j.id, j.kind, j.payload, j.attempt, j.fence, j.traceparent,
                    j.workflow_run_id, j.workflow_step,
                    extract(epoch FROM (j.heartbeat_at - j.available_at))::double precision AS queue_age
                """,
                (tenant_id, tenant_id, tenant_id, pool,
                 None if supported_kinds is None else list(supported_kinds),
                 None if supported_kinds is None else list(supported_kinds),
                 list(WORKFLOW_START_ROLES), worker_id, lease_seconds),
            ).fetchone()
            if row is None:
                return None
            append_event(
                conn, tenant_id, worker_id, "runtime.job.claimed", row["id"],
                {"attempt": row["attempt"], "fence": row["fence"]},
            )
            payload = json.loads(row["payload"])
            if row["kind"] == "digest.verify_dependencies.v1":
                payload["document"] = prerequisite_results(conn, tenant_id, row["id"])
            return Claim(
                tenant_id, row["id"], worker_id, row["fence"], row["kind"], payload,
                row["traceparent"], row["workflow_run_id"], row["workflow_step"], row["queue_age"],
            )

    @staticmethod
    def _owned_job(conn, claim: Claim):
        return conn.execute(
            """
            SELECT * FROM runtime_jobs WHERE tenant_id = %s AND id = %s AND status = 'running'
            AND worker_id = %s AND fence = %s FOR UPDATE
            """,
            (claim.tenant_id, claim.job_id, claim.worker_id, claim.fence),
        ).fetchone()

    def heartbeat(self, claim: Claim, lease_seconds: int) -> bool:
        if not 1 <= lease_seconds <= 300:
            raise ValueError("lease duration must be between 1 and 300 seconds")
        with self.db.transaction(claim.tenant_id) as conn:
            row = self._owned_job(conn, claim)
            if row is None or row["cancel_requested"]:
                return False
            updated = conn.execute(
                """
                UPDATE runtime_jobs SET heartbeat_at = clock_timestamp(),
                    lease_expires_at = clock_timestamp() + make_interval(secs => %s)
                WHERE tenant_id = %s AND id = %s AND lease_expires_at > clock_timestamp()
                """,
                (lease_seconds, claim.tenant_id, claim.job_id),
            ).rowcount
            return bool(updated)

    def mark_effect_started(self, claim: Claim) -> bool:
        """Record the dispatch boundary before a trusted handler touches an external system."""
        with self.db.transaction(claim.tenant_id) as conn:
            organization = lock_organization(conn, claim.tenant_id)
            if organization is None or not organization["enabled"]:
                return False
            row = self._owned_job(conn, claim)
            if row is None or row["cancel_requested"] or row["effect_started"]:
                return False
            return self._record_effect_started(conn, claim, row)

    @staticmethod
    def _record_effect_started(conn, claim: Claim, row) -> bool:
        updated = conn.execute(
            """
            UPDATE runtime_jobs SET effect_started = true, updated_at = clock_timestamp()
            WHERE tenant_id = %s AND id = %s AND lease_expires_at > clock_timestamp()
            """,
            (claim.tenant_id, claim.job_id),
        ).rowcount
        if updated:
            append_event(conn, claim.tenant_id, claim.worker_id, "runtime.job.effect_started", claim.job_id,
                         {"attempt": row["attempt"], "fence": claim.fence})
        return bool(updated)

    @staticmethod
    def _bound_action(conn, row):
        table = ACTION_RESERVATIONS[row["kind"]]
        return conn.execute(
            f"""
            SELECT a.*, b.credential_id, b.issuer, b.subject, b.identity_expires_at,
                   b.fingerprint AS bound_fingerprint, r.deadline_at > clock_timestamp() AS in_time
            FROM {table} b
            JOIN actions a ON (a.tenant_id, a.id) = (b.tenant_id, b.action_id)
            JOIN runtime_workflow_runs r ON (r.tenant_id, r.id) = (b.tenant_id, %s)
            WHERE b.tenant_id = %s AND b.job_id = %s
            """,
            (row["workflow_run_id"], row["tenant_id"], row["id"]),
        ).fetchone()

    def apply_counter_job(
        self, claim: Claim, actions: ActionService,
    ) -> tuple[str, str, CounterInput, bool] | None:
        """Commit the permit, conditional write, outbox and effect marker in one database transaction."""
        with self.db.transaction(claim.tenant_id) as conn:
            organization = lock_organization(conn, claim.tenant_id)
            if organization is None:
                return None
            stop_ineligible_workflows(conn, claim.tenant_id, claim.worker_id)
            row = self._owned_job(conn, claim)
            if row is None or row["kind"] != COUNTER_HANDLER or row["effect_started"]:
                return None
            if not conn.execute(
                "SELECT %s > clock_timestamp() AS valid", (row["lease_expires_at"],),
            ).fetchone()["valid"]:
                return None
            if row["cancel_requested"] or not organization["enabled"]:
                self._settle(conn, row, "cancelled", None)
                return None
            action = self._bound_action(conn, row)
            if action is None or action["fingerprint"] != action["bound_fingerprint"]:
                self._settle(conn, row, "failed", "WORKFLOW_ACTION_BINDING_INVALID")
                return None
            approved = conn.execute(
                f"SELECT ({LIVE_WORKFLOW_APPROVAL}) AS allowed FROM runtime_jobs j WHERE j.id = %s",
                (claim.job_id,),
            ).fetchone()["allowed"]
            if not approved:
                self._settle(conn, row, "failed", "WORKFLOW_APPROVAL_CHANGED")
                return None
            principal = Principal(
                claim.tenant_id, row["requester_id"], "service_agent", agent_id=action["agent_id"],
                credential_id=action["credential_id"], issuer=action["issuer"], subject=action["subject"],
                expires_at=action["identity_expires_at"],
            )
            try:
                with conn.transaction():
                    if not action["in_time"]:
                        raise RuntimeErrorResponse(409, "WORKFLOW_EFFECT_DEADLINE")
                    if not self._record_effect_started(conn, claim, row):
                        raise RuntimeErrorResponse(409, "WORKER_LEASE_EXPIRED")
                    form, applied = actions.apply_counter(
                        conn, principal, action["id"], action, workflow_job_id=claim.job_id,
                    )
                    clocks = conn.execute(
                        """
                        SELECT lease_expires_at > clock_timestamp() AS lease_valid,
                            r.deadline_at > clock_timestamp() AS workflow_in_time
                        FROM runtime_jobs j JOIN runtime_workflow_runs r
                            ON (r.tenant_id, r.id) = (j.tenant_id, j.workflow_run_id)
                        WHERE j.id = %s
                        """, (claim.job_id,),
                    ).fetchone()
                    if not clocks["lease_valid"]:
                        raise RuntimeErrorResponse(409, "WORKER_LEASE_EXPIRED")
                    if not clocks["workflow_in_time"]:
                        raise RuntimeErrorResponse(409, "WORKFLOW_EFFECT_DEADLINE")
            except HTTPException as exc:
                detail = {
                    401: "WORKFLOW_ACTION_CREDENTIAL_REVOKED", 423: "WORKFLOW_ACTION_LOCKED",
                    429: "WORKFLOW_ACTION_QUOTA", 409: "WORKFLOW_ACTION_PERMIT_CHANGED",
                }.get(exc.status_code, "WORKFLOW_ACTION_DENIED")
                self._settle(conn, row, "failed", detail)
                return None
            except RuntimeErrorResponse as exc:
                if exc.code != "WORKER_LEASE_EXPIRED":
                    self._settle(conn, row, "failed", exc.code)
                return None
            return action["id"], action["resource"], form, applied

    @staticmethod
    def counter_result(action: dict) -> tuple[dict, str | None, bool]:
        outcome = action["verification_state"]
        known = outcome in {"VERIFIED_SUCCESS", "VERIFIED_FAILURE", "CONFLICT"}
        return (
            {"action_id": action["id"], "verification_state": outcome, "action_fingerprint": action["fingerprint"]},
            None if outcome == "VERIFIED_SUCCESS" else f"WORKFLOW_ACTION_{outcome}",
            known,
        )

    def _recover_counter_job(self, conn, row) -> None:
        action = self._bound_action(conn, row)
        if (action is None or action["fingerprint"] != action["bound_fingerprint"]
                or action["state"] not in {"DISPATCHED", "COMPLETED"}):
            self._settle(conn, row, "failed", "WORKFLOW_ACTION_OUTCOME_UNCONFIRMED")
            return
        carrier = {"traceparent": row["traceparent"]} if row["traceparent"] else {}
        with tracer.start_as_current_span("syndra.runtime.counter.recover", context=trace_context.extract(carrier)):
            observed_action = ActionService.observe_counter_locked(
                conn, action, ActionService.counter_form(action), applied=None,
            )
            result, error, known = self.counter_result(observed_action)
            self._settle(conn, row, "failed" if error else "succeeded", error, result=result, observed=known)

    @staticmethod
    def _external_effect_allowed(conn, claim: Claim) -> bool:
        return conn.execute(
            f"""
            SELECT NOT j.cancel_requested AND j.lease_expires_at > clock_timestamp()
                AND r.status = 'running' AND NOT r.paused AND NOT r.cancel_requested
                AND r.deadline_at > clock_timestamp()
                AND ({LIVE_WORKFLOW_APPROVAL}) AS allowed
            FROM runtime_jobs j JOIN runtime_workflow_runs r
                ON (r.tenant_id, r.id) = (j.tenant_id, j.workflow_run_id)
            WHERE (j.tenant_id, j.id) = (%s, %s)
            """,
            (claim.tenant_id, claim.job_id),
        ).fetchone()["allowed"]

    def prepare_verified_job(self, claim: Claim, actions: ActionService) -> tuple[EffectProbe, Principal] | None:
        """Pin the action intent and workflow effect boundary in the same transaction."""
        with self.db.transaction(claim.tenant_id) as conn:
            organization = lock_organization(conn, claim.tenant_id)
            if organization is None:
                return None
            stop_ineligible_workflows(conn, claim.tenant_id, claim.worker_id)
            row = self._owned_job(conn, claim)
            if row is None or row["kind"] != VERIFIED_EFFECT_HANDLER or row["effect_started"]:
                return None
            if not organization["enabled"] or not self._external_effect_allowed(conn, claim):
                return None
            action = self._bound_action(conn, row)
            if action is None or action["fingerprint"] != action["bound_fingerprint"]:
                self._settle(conn, row, "failed", "WORKFLOW_ACTION_BINDING_INVALID")
                return None
            principal = Principal(
                claim.tenant_id, row["requester_id"], "service_agent", agent_id=action["agent_id"],
                credential_id=action["credential_id"], issuer=action["issuer"], subject=action["subject"],
                expires_at=action["identity_expires_at"],
            )
            try:
                with conn.transaction():
                    if not self._record_effect_started(conn, claim, row):
                        raise RuntimeErrorResponse(409, "WORKER_LEASE_EXPIRED")
                    probe = actions.prepare_verified_effect(conn, principal, action["id"], workflow_job_id=claim.job_id)
                    if not self._external_effect_allowed(conn, claim):
                        raise RuntimeErrorResponse(409, "WORKFLOW_EFFECT_AUTHORITY_CHANGED")
            except RuntimeErrorResponse:
                return None
            except HTTPException:
                self._settle(conn, row, "failed", "WORKFLOW_CONNECTOR_PERMIT_DENIED")
                return None
            return probe, principal

    def permits_verified_dispatch(self, conn, claim: Claim) -> bool:
        row = self._owned_job(conn, claim)
        return bool(row and row["kind"] == VERIFIED_EFFECT_HANDLER and row["effect_started"]
                    and self._external_effect_allowed(conn, claim))

    def _settle_verified_effect(self, conn, row) -> bool:
        action = self._bound_action(conn, row)
        if action is None or action["fingerprint"] != action["bound_fingerprint"]:
            self._settle(conn, row, "failed", "WORKFLOW_ACTION_OUTCOME_UNCONFIRMED")
            return True
        if action["state"] == "DISPATCHED":
            # The outbox owns observation. Never requeue or revive the expired
            # execution lease while it is waiting for independent evidence.
            return False
        outcome = action["verification_state"]
        if action["state"] == "CANCELLED" or outcome == "CANCELLED_BEFORE_EFFECT":
            self._settle(conn, row, "cancelled", None, observed=True)
            return True
        if action["state"] != "COMPLETED":
            self._settle(conn, row, "failed", "WORKFLOW_ACTION_OUTCOME_UNCONFIRMED")
            return True
        result, error, known = self.counter_result(action)
        self._settle(conn, row, "failed" if error else "succeeded", error, result=result, observed=known)
        return True

    def finish_verified_job(self, claim: Claim) -> bool:
        with self.db.transaction(claim.tenant_id) as conn:
            if lock_organization(conn, claim.tenant_id) is None:
                return False
            row = self._owned_job(conn, claim)
            if row is None or row["kind"] != VERIFIED_EFFECT_HANDLER or not row["effect_started"]:
                return False
            if not conn.execute(
                "SELECT %s > clock_timestamp() AS valid", (row["lease_expires_at"],),
            ).fetchone()["valid"]:
                return False
            return self._settle_verified_effect(conn, row)

    @staticmethod
    def _bound_model(conn, row) -> dict | None:
        return conn.execute(
            """
            SELECT m.id, m.model_id, m.principal_id, m.agent_id, m.request_digest, m.state,
                m.outcome_code, m.input_tokens, m.output_tokens, m.actual_nano_usd, m.usage_source,
                m.output_digest, m.dispatch_deadline > clock_timestamp() AS waiting,
                b.request_digest AS bound_digest, b.credential_id, b.issuer, b.subject, b.identity_expires_at,
                r.deadline_at, LEAST(r.deadline_at, j.lease_expires_at)
                         > clock_timestamp() + make_interval(secs => %s) AS dispatch_window
            FROM runtime_model_requests b
            JOIN model_requests m ON (m.tenant_id, m.id) = (b.tenant_id, b.request_id)
            JOIN runtime_jobs j ON (j.tenant_id, j.id) = (b.tenant_id, b.job_id)
            JOIN runtime_workflow_runs r ON (r.tenant_id, r.id) = (j.tenant_id, j.workflow_run_id)
            WHERE (b.tenant_id, b.job_id) = (%s, %s)
            """, (PROVIDER_TIMEOUT + 2, row["tenant_id"], row["id"]),
        ).fetchone()

    def prepare_model_job(
        self, claim: Claim, broker: ModelBroker, prompts: dict[tuple[str, str], str],
    ) -> PreparedModel | None:
        """Commit the fenced job marker with the existing one-use model dispatch permit."""
        with self.db.transaction(claim.tenant_id) as conn:
            organization = lock_organization(conn, claim.tenant_id)
            if organization is None:
                return None
            stop_ineligible_workflows(conn, claim.tenant_id, claim.worker_id)
            row = self._owned_job(conn, claim)
            if row is None or row["kind"] != MODEL_HANDLER or row["effect_started"]:
                return None
            if not organization["enabled"] or not self._external_effect_allowed(conn, claim):
                return None
            request = self._bound_model(conn, row)
            payload = json.loads(row["payload"])
            if (request is None or request["request_digest"] != request["bound_digest"]
                    or request["principal_id"] != row["requester_id"] or request["model_id"] != payload["model_id"]):
                self._settle(conn, row, "failed", "WORKFLOW_MODEL_BINDING_INVALID")
                return None
            prompt = prompts.get((claim.tenant_id, payload["prompt_ref"]))
            if prompt is None or not request["dispatch_window"]:
                error = "WORKFLOW_MODEL_PROMPT_MISSING" if prompt is None else "WORKFLOW_MODEL_DEADLINE"
                self._settle(conn, row, "failed", error)
                return None
            actor = Principal(
                claim.tenant_id, row["requester_id"], "service_agent", agent_id=request["agent_id"],
                credential_id=request["credential_id"], issuer=request["issuer"], subject=request["subject"],
                expires_at=request["identity_expires_at"],
            )
            try:
                with conn.transaction():
                    if not self._record_effect_started(conn, claim, row):
                        return None
                    granted, provider = broker.begin_locked(
                        conn, organization, actor, request["id"], prompt, workflow_job_id=claim.job_id,
                    )
                    if provider is None:
                        raise HTTPException(409, "The reserved model request is unavailable")
                    if not self._external_effect_allowed(conn, claim):
                        raise RuntimeErrorResponse(409, "WORKFLOW_MODEL_AUTHORITY_CHANGED")
            except RuntimeErrorResponse:
                return None
            except HTTPException:
                self._settle(conn, row, "failed", "WORKFLOW_MODEL_PERMIT_DENIED")
                return None
            granted["dispatch_deadline"] = min(granted["dispatch_deadline"], request["deadline_at"], row["lease_expires_at"])
            return PreparedModel(actor, granted, provider, prompt)

    def finish_model_job(self, claim: Claim, broker: ModelBroker, prepared: PreparedModel, result: ProviderResult) -> bool:
        with self.db.transaction(claim.tenant_id) as conn:
            if lock_organization(conn, claim.tenant_id) is None:
                return False
            # The original provider observation can settle accounting even if the workflow lease has expired.
            broker.finish_locked(conn, prepared.principal, prepared.row["id"], result)
            row = self._owned_job(conn, claim)
            if row is None or row["kind"] != MODEL_HANDLER or not row["effect_started"]:
                return False
            if not conn.execute("SELECT %s > clock_timestamp() AS valid", (row["lease_expires_at"],)).fetchone()["valid"]:
                return False
            return self._settle_model_effect(conn, row)

    def _settle_model_effect(self, conn, row) -> bool:
        request = self._bound_model(conn, row)
        if request is None or request["request_digest"] != request["bound_digest"]:
            self._settle(conn, row, "uncertain", "WORKFLOW_MODEL_OUTCOME_UNCONFIRMED")
            return True
        if request["state"] == "dispatched" and request["waiting"]:
            # Neither a retry nor releasing the held usage is safe before an observation.
            return False
        result = {"model_request_id": request["id"], "model_state": request["state"]}
        if request["state"] == "expired" and request["outcome_code"] == LOCAL_DISPATCH_DEADLINE:
            result["outcome_code"] = LOCAL_DISPATCH_DEADLINE
            self._settle(conn, row, "failed", "WORKFLOW_MODEL_DEADLINE", result=result, observed=True)
            return True
        if request["state"] != "settled" or request["usage_source"] != "provider_reported":
            self._settle(conn, row, "uncertain", "WORKFLOW_MODEL_OUTCOME_UNCONFIRMED", result=result)
            return True
        result.update({key: request[key] for key in (
            "outcome_code", "input_tokens", "output_tokens", "actual_nano_usd", "usage_source", "output_digest",
        )})
        success = request["outcome_code"] == "provider_reported"
        self._settle(conn, row, "succeeded" if success else "failed", None if success else "WORKFLOW_MODEL_REPORTED_FAILURE",
                     result=result, observed=True)
        return True

    def finish(
        self, claim: Claim, result: dict[str, Any] | None = None, *,
        error_code: str | None = None, retryable: bool = False, observed: bool = False
    ) -> bool:
        with self.db.transaction(claim.tenant_id) as conn:
            lock_organization(conn, claim.tenant_id)
            row = self._owned_job(conn, claim)
            if row is None or not conn.execute(
                "SELECT %s > clock_timestamp() AS valid", (row["lease_expires_at"],)
            ).fetchone()["valid"]:
                return False
            self._settle(
                conn, row, "failed" if error_code else "succeeded", error_code,
                result=result, retryable=retryable, observed=observed,
            )
            return True

    @staticmethod
    def _settle(
        conn, row, status: str, error_code: str | None, *,
        result: dict[str, Any] | None = None, retryable: bool = False, observed: bool = False
    ) -> None:
        delay = 0.0
        if row["effect_started"] and not observed:
            status = "uncertain"
            error_code = error_code or "EFFECT_UNCONFIRMED"
        elif row["cancel_requested"] and not row["effect_started"]:
            status, error_code, result = "cancelled", None, None
        elif retryable and not row["effect_started"] and row["attempt"] < row["max_attempts"]:
            status = "queued"
            delay = float(2 ** (row["attempt"] - 1)) + secrets.randbelow(1000) / 1000
        attempt_status = "retry" if status == "queued" else status
        conn.execute(
            """
            WITH attempt AS (
                INSERT INTO runtime_attempts (
                    tenant_id, job_id, attempt, fence, worker_id, status, effect_started, error_code
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING tenant_id, job_id
            )
            UPDATE runtime_jobs AS job SET status = %s, worker_id = NULL, lease_expires_at = NULL,
                updated_at = clock_timestamp(), available_at = clock_timestamp() + make_interval(secs => %s),
                result = %s, error_code = %s
            FROM attempt WHERE job.tenant_id = attempt.tenant_id AND job.id = attempt.job_id
            """,
            (
                row["tenant_id"], row["id"], row["attempt"], row["fence"],
                row["worker_id"], attempt_status, row["effect_started"], error_code,
                status, delay, Jsonb(result) if result is not None and status != "queued" else None,
                error_code,
            ),
        )
        append_event(
            conn, row["tenant_id"], row["worker_id"], f"runtime.job.{attempt_status}", row["id"],
            {"attempt": row["attempt"], "fence": row["fence"], "error_code": error_code},
        )
        run_id = row["workflow_run_id"]
        if run_id is not None and status != "queued":
            if status in {"cancelled", "failed", "uncertain"}:
                cancel_pending(conn, row["tenant_id"], run_id)
            settle_workflow(conn, row["tenant_id"], run_id, row["worker_id"])
