from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from psycopg.types.json import Jsonb

from ..actions import ActionService
from ..audit import append_event, lock_organization
from ..commercial import UTC_MONTH
from ..auth import Principal, require_principal, validate_current
from ..effects import EFFECT_OPERATIONS
from ..models import Identifier
from ..telemetry import trace_context
from .api import runtime_store, translate_error
from .model_steps import model_workflows_enabled
from .models import canonical_bytes, digest
from .store import RuntimeErrorResponse, RuntimeStore
from .workflow_models import (
    ACTION_HANDLERS, ACTION_RESERVATIONS, COUNTER_HANDLER, MODEL_HANDLER,
    DefinitionPage, DefinitionRevision, DefinitionWrite, Launch, Run, RunDetail,
    RunPage, Vote, WorkerPage, WORKFLOW_START_ROLES,
)
from .workflow_state import cancel_pending, prerequisite_results, settle_workflow

router = APIRouter(prefix="/v1/runtime", tags=["Workflow orchestration"])
Actor = Annotated[Principal, Depends(require_principal)]
Runtime = Annotated[RuntimeStore, Depends(runtime_store)]
RunId = Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")]
Revision = Annotated[int, Path(ge=1, le=2_147_483_647)]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0, le=10000)]
AUTHOR_ROLES = ("owner", "admin", "operator")
START_ROLES = WORKFLOW_START_ROLES
READ_ROLES = (*START_ROLES, "security_admin", "policy_admin", "auditor", "approver")
RUN_FIELDS = """
    id, definition_id, revision, requester_id, attempt_budget, status, paused,
    cancel_requested, created_at, updated_at, deadline_seconds, deadline_at, stop_reason
"""


@contextmanager
def _transaction(runtime: RuntimeStore, actor: Principal, *, write: bool = False):
    try:
        with runtime.db.transaction(actor.tenant_id) as conn:
            if write:
                lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            yield conn
    except RuntimeErrorResponse as exc:
        raise translate_error(exc) from exc


def _requester(actor: Principal) -> str | None:
    return actor.id if actor.role in {"service_agent", "developer"} else None


def _definition(conn, definition_id: str, revision: int) -> dict:
    row = conn.execute(
        """
        SELECT id, revision, fingerprint, definition, created_at
        FROM runtime_workflow_definitions WHERE id = %s AND revision = %s
        """,
        (definition_id, revision),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "WORKFLOW_DEFINITION_NOT_FOUND")
    if isinstance(row["definition"], str):
        row["definition"] = json.loads(row["definition"])
    return row


def _run(conn, run_id: str, actor: Principal) -> dict:
    requester = _requester(actor)
    row = conn.execute(
        f"""
        SELECT {RUN_FIELDS} FROM runtime_workflow_runs
        WHERE id = %s AND (%s::text IS NULL OR requester_id = %s)
        """,
        (run_id, requester, requester),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "WORKFLOW_RUN_NOT_FOUND")
    return row


def _step_fingerprint(conn, tenant_id: str, step: dict) -> str | None:
    if not step["approval_role"] or step["status"] != "queued":
        return step["workflow_approval_hash"]
    parents = prerequisite_results(conn, tenant_id, step["id"])
    if len(parents) != step["dependency_count"]:
        return None
    return digest({"step_input": step["input_hash"], "prerequisite_results": parents})


def _steps(conn, run_id: str) -> list[dict]:
    return conn.execute(
        """
        SELECT j.id, j.workflow_step, j.kind, j.worker_pool, j.status, j.attempt, j.fence,
            j.workflow_approval_role AS approval_role, j.workflow_approval_hash,
            j.input_hash, j.result, j.error_code,
            CASE WHEN COALESCE(b.action_id, e.action_id) IS NOT NULL
                THEN jsonb_build_object('action_id', COALESCE(b.action_id, e.action_id),
                                        'fingerprint', COALESCE(b.fingerprint, e.fingerprint))
            END AS action_binding,
            m.request_id AS model_request_id,
            (SELECT count(*) FROM runtime_workflow_dependencies d
             WHERE d.tenant_id = j.tenant_id AND d.job_id = j.id) AS dependency_count
        FROM runtime_jobs j LEFT JOIN runtime_counter_actions b
            ON (b.tenant_id, b.job_id) = (j.tenant_id, j.id)
        LEFT JOIN runtime_verified_effect_actions e ON (e.tenant_id, e.job_id) = (j.tenant_id, j.id)
        LEFT JOIN runtime_model_requests m ON (m.tenant_id, m.job_id) = (j.tenant_id, j.id)
        WHERE j.workflow_run_id = %s ORDER BY j.workflow_step
        """,
        (run_id,),
    ).fetchall()


def _detail(conn, run: dict, actor: Principal) -> RunDetail:
    steps = []
    for step in _steps(conn, run["id"]):
        step["approval_fingerprint"] = _step_fingerprint(conn, actor.tenant_id, step)
        del step["input_hash"], step["workflow_approval_hash"], step["dependency_count"]
        steps.append(step)
    return RunDetail(**run, steps=steps)


@router.put("/workflow-definitions/{definition_id}", response_model=DefinitionRevision, status_code=201)
def publish_definition(definition_id: Identifier, form: DefinitionWrite, actor: Actor, runtime: Runtime):
    actor.require(*AUTHOR_ROLES)
    value = form.model_dump(mode="json", exclude={"expected_revision"})
    with _transaction(runtime, actor, write=True) as conn:
        latest = conn.execute(
            "SELECT coalesce(max(revision), 0) AS revision FROM runtime_workflow_definitions WHERE id = %s",
            (definition_id,),
        ).fetchone()["revision"]
        if latest != form.expected_revision:
            raise HTTPException(409, "WORKFLOW_REVISION_CONFLICT")
        fingerprint = digest(value)
        # A JSON string preserves the canonical numeric representation across a JSONB round trip.
        stored_definition = Jsonb(canonical_bytes(value).decode("utf-8"))
        row = conn.execute(
            """
            INSERT INTO runtime_workflow_definitions (tenant_id, id, revision, name, definition, fingerprint)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id, revision, fingerprint, definition, created_at
            """,
            (actor.tenant_id, definition_id, latest + 1, form.name, stored_definition, fingerprint),
        ).fetchone()
        row["definition"] = value
        append_event(conn, actor.tenant_id, actor.id, "runtime.definition.published", definition_id,
                     {"revision": row["revision"], "fingerprint": fingerprint})
        return row


@router.get("/workflow-definitions", response_model=DefinitionPage)
def list_definitions(actor: Actor, runtime: Runtime, limit: Limit = 50, offset: Offset = 0):
    actor.require(*READ_ROLES)
    with _transaction(runtime, actor) as conn:
        return {"items": conn.execute(
            """
            SELECT DISTINCT ON (id) id, revision, name, fingerprint, created_at
            FROM runtime_workflow_definitions ORDER BY id, revision DESC LIMIT %s OFFSET %s
            """,
            (limit, offset),
        ).fetchall()}


@router.get("/workflow-definitions/{definition_id}/{revision}", response_model=DefinitionRevision)
def get_definition_revision(definition_id: Identifier, revision: Revision, actor: Actor, runtime: Runtime):
    actor.require(*READ_ROLES)
    with _transaction(runtime, actor) as conn:
        return _definition(conn, definition_id, revision)


def validate_action_bindings(conn, actor: Principal, steps: list[dict], bindings: dict[str, dict]) -> None:
    bound_kinds = {step["id"]: step["kind"] for step in steps if step["kind"] in ACTION_HANDLERS}
    if set(bindings) != bound_kinds.keys():
        raise HTTPException(422, "WORKFLOW_ACTION_BINDINGS_MISMATCH")
    if not bindings:
        return
    actor.require("service_agent")
    unique = {item["action_id"] for item in bindings.values()}
    if len(unique) != len(bindings):
        raise HTTPException(422, "WORKFLOW_ACTION_BINDINGS_MUST_BE_DISTINCT")
    for step_id, item in bindings.items():
        action = conn.execute(
            "SELECT * FROM actions WHERE id = %s AND agent_id = %s AND initiator_id = %s",
            (item["action_id"], actor.agent_id, actor.id),
        ).fetchone()
        if action is None:
            raise HTTPException(404, "WORKFLOW_ACTION_NOT_FOUND")
        if action["fingerprint"] != item["fingerprint"] or action["state"] != "READY":
            raise HTTPException(409, "WORKFLOW_ACTION_NOT_READY")
        if bound_kinds[step_id] == COUNTER_HANDLER:
            ActionService.counter_form(action)
        elif action["operation"] not in EFFECT_OPERATIONS:
            raise HTTPException(422, "WORKFLOW_ACTION_CONNECTOR_UNAVAILABLE")
    if conn.execute(
        """
        SELECT 1 FROM runtime_counter_actions WHERE action_id = ANY(%s)
        UNION ALL
        SELECT 1 FROM runtime_verified_effect_actions WHERE action_id = ANY(%s)
        LIMIT 1
        """, (list(unique), list(unique)),
    ).fetchone():
        raise HTTPException(409, "WORKFLOW_ACTION_ALREADY_BOUND")


def _validate_model_bindings(conn, actor: Principal, steps: list[dict], bindings: dict[str, str]) -> dict[str, str]:
    model_steps = {step["id"]: step["payload"] for step in steps if step["kind"] == MODEL_HANDLER}
    if bindings.keys() != model_steps.keys() or len(set(bindings.values())) != len(bindings):
        raise HTTPException(422, "WORKFLOW_MODEL_BINDINGS_MISMATCH")
    if not bindings:
        return {}
    if not model_workflows_enabled():
        raise HTTPException(409, "WORKFLOW_MODEL_HANDLER_DISABLED")
    actor.require("service_agent")
    request_ids = list(bindings.values())
    rows = {row["id"]: row for row in conn.execute(
        f"""
        SELECT id, model_id, request_digest, state = 'reserved' AND expires_at > clock_timestamp()
            AND month = {UTC_MONTH} AS eligible
        FROM model_requests
        WHERE id = ANY(%s) AND principal_id = %s AND agent_id = %s
        """, (request_ids, actor.id, actor.agent_id),
    ).fetchall()}
    if rows.keys() != set(request_ids):
        raise HTTPException(404, "WORKFLOW_MODEL_RESERVATION_NOT_FOUND")
    for step, request_id in bindings.items():
        row = rows[request_id]
        if not row["eligible"] or row["model_id"] != model_steps[step]["model_id"]:
            raise HTTPException(409, "WORKFLOW_MODEL_RESERVATION_NOT_READY")
    if conn.execute(
        "SELECT 1 FROM runtime_model_requests WHERE request_id = ANY(%s) LIMIT 1", (request_ids,),
    ).fetchone():
        raise HTTPException(409, "WORKFLOW_MODEL_RESERVATION_ALREADY_BOUND")
    return {step: rows[request_id]["request_digest"] for step, request_id in bindings.items()}


def _job_input(tenant_id: str, run_id: str, definition: str, step: dict, actions: dict,
               models: dict[str, str], request_digests: dict[str, str]) -> str:
    step_id = step["id"]
    value = {"tenant": tenant_id, "run": run_id, "definition": definition, "step": step,
             "action_binding": actions.get(step_id)}
    if step_id in models:
        value["model_binding"] = {"request_id": models[step_id], "request_digest": request_digests[step_id]}
    return digest(value)


@router.post("/workflow-runs", response_model=RunDetail, status_code=202)
def launch_workflow(form: Launch, actor: Actor, runtime: Runtime):
    actor.require(*START_ROLES)
    tenant_id = actor.tenant_id
    bindings = {key: item.model_dump() for key, item in form.action_bindings.items()}
    models = form.model_request_bindings
    trace_carrier: dict[str, str] = {}
    trace_context.inject(trace_carrier)
    with _transaction(runtime, actor, write=True) as conn:
        previous = conn.execute(
            f"""
            SELECT {RUN_FIELDS} FROM runtime_workflow_runs WHERE requester_id = %s AND idempotency_key = %s
            """,
            (actor.id, form.idempotency_key),
        ).fetchone()
        if previous:
            if any(previous[key] != getattr(form, key) for key in (
                "definition_id", "revision", "attempt_budget", "deadline_seconds",
            )):
                raise HTTPException(409, "WORKFLOW_IDEMPOTENCY_CONFLICT")
            detail = _detail(conn, previous, actor)
            if {step.workflow_step: step.action_binding.model_dump()
                    for step in detail.steps if step.action_binding is not None} != bindings:
                raise HTTPException(409, "WORKFLOW_IDEMPOTENCY_CONFLICT")
            if {step.workflow_step: step.model_request_id for step in detail.steps
                    if step.model_request_id is not None} != models:
                raise HTTPException(409, "WORKFLOW_IDEMPOTENCY_CONFLICT")
            return detail
        definition = _definition(conn, form.definition_id, form.revision)
        steps = definition["definition"]["steps"]
        if sum(step["max_attempts"] for step in steps) > form.attempt_budget:
            raise HTTPException(422, "WORKFLOW_ATTEMPT_BUDGET_EXCEEDED")
        validate_action_bindings(conn, actor, steps, bindings)
        request_digests = _validate_model_bindings(conn, actor, steps, models)
        runtime.reserve_queue(conn, tenant_id, len(steps))
        run_id = uuid.uuid4().hex
        row = conn.execute(
            f"""
            INSERT INTO runtime_workflow_runs
                (tenant_id, id, definition_id, revision, requester_id, requester_agent_id, idempotency_key,
                 attempt_budget, deadline_seconds, deadline_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, clock_timestamp() + make_interval(secs => %s))
            RETURNING {RUN_FIELDS}
            """,
            (tenant_id, run_id, form.definition_id, form.revision, actor.id, actor.agent_id, form.idempotency_key,
             form.attempt_budget, form.deadline_seconds, form.deadline_seconds),
        ).fetchone()
        job_ids = {step["id"]: uuid.uuid4().hex for step in steps}
        with conn.cursor() as cursor:
            cursor.executemany(
                """
                INSERT INTO runtime_jobs (
                    tenant_id, id, requester_id, kind, payload, input_hash, idempotency_key,
                    priority, max_attempts, traceparent, workflow_run_id, workflow_step,
                    workflow_approval_role, worker_pool
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                [
                    (tenant_id, job_ids[step["id"]], actor.id, step["kind"],
                     canonical_bytes(step["payload"]).decode("utf-8"),
                     _job_input(tenant_id, run_id, definition["fingerprint"], step, bindings, models, request_digests),
                     job_ids[step["id"]], step["priority"], step["max_attempts"], trace_carrier.get("traceparent"),
                     run_id, step["id"], step["approval_role"], step["pool"])
                    for step in steps
                ],
            )
            cursor.executemany(
                """
                INSERT INTO runtime_workflow_dependencies (tenant_id, run_id, job_id, prerequisite_job_id)
                VALUES (%s, %s, %s, %s)
                """,
                [
                    (tenant_id, run_id, job_ids[step["id"]], job_ids[parent])
                    for step in steps for parent in step["depends_on"]
                ],
            )
            for kind, table in ACTION_RESERVATIONS.items():
                selected = [step["id"] for step in steps if step["kind"] == kind]
                if not selected:
                    continue
                cursor.executemany(
                    f"""
                    INSERT INTO {table}
                        (tenant_id, job_id, action_id, fingerprint, credential_id, issuer, subject, identity_expires_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                    """,
                    [(tenant_id, job_ids[step_id], bindings[step_id]["action_id"], bindings[step_id]["fingerprint"],
                      actor.credential_id, actor.issuer, actor.subject, actor.expires_at)
                     for step_id in selected],
                )
            if models:
                cursor.executemany(
                    """
                    INSERT INTO runtime_model_requests
                        (tenant_id, job_id, request_id, request_digest, credential_id, issuer, subject, identity_expires_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    [(tenant_id, job_ids[step], request_id, request_digests[step],
                      actor.credential_id, actor.issuer, actor.subject, actor.expires_at)
                     for step, request_id in models.items()],
                )
        append_event(conn, tenant_id, actor.id, "runtime.workflow.queued", run_id,
                     {"definition_id": form.definition_id, "revision": form.revision,
                      "attempt_budget": form.attempt_budget, "deadline_seconds": form.deadline_seconds,
                      "steps": len(steps)})
        return _detail(conn, row, actor)


@router.get("/workflow-runs", response_model=RunPage)
def list_workflow_runs(actor: Actor, runtime: Runtime, limit: Limit = 50, offset: Offset = 0):
    actor.require(*READ_ROLES)
    requester = _requester(actor)
    with _transaction(runtime, actor) as conn:
        return {"items": conn.execute(
            f"""
            SELECT {RUN_FIELDS} FROM runtime_workflow_runs
            WHERE (%s::text IS NULL OR requester_id = %s)
            ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s
            """,
            (requester, requester, limit, offset),
        ).fetchall()}


@router.get("/workflow-runs/{run_id}", response_model=RunDetail)
def get_workflow_run(run_id: RunId, actor: Actor, runtime: Runtime):
    actor.require(*READ_ROLES)
    with _transaction(runtime, actor) as conn:
        return _detail(conn, _run(conn, run_id, actor), actor)


@router.post("/workflow-runs/{run_id}/control/{command}", response_model=RunDetail)
def control_workflow(
    run_id: RunId, command: Literal["pause", "resume", "cancel"], actor: Actor, runtime: Runtime,
):
    actor.require(*(START_ROLES if command == "cancel" else AUTHOR_ROLES))
    tenant_id = actor.tenant_id
    with _transaction(runtime, actor, write=True) as conn:
        row = _run(conn, run_id, actor)
        if command == "cancel" and row["cancel_requested"]:
            return _detail(conn, row, actor)
        if row["status"] != "running" or row["cancel_requested"]:
            raise HTTPException(409, "WORKFLOW_RUN_TERMINAL")
        if command != "cancel" and row["paused"] == (command == "pause"):
            return _detail(conn, row, actor)
        conn.execute(
            """
            UPDATE runtime_workflow_runs SET paused = %s, cancel_requested = %s, updated_at = clock_timestamp()
            WHERE id = %s
            """,
            (command == "pause", command == "cancel", run_id),
        )
        append_event(conn, tenant_id, actor.id, f"runtime.workflow.control.{command}", run_id, {})
        if command == "cancel":
            cancel_pending(conn, tenant_id, run_id)
            settle_workflow(conn, tenant_id, run_id, actor.id)
        return _detail(conn, _run(conn, run_id, actor), actor)


@router.post("/workflow-runs/{run_id}/steps/{step_id}/approval", response_model=RunDetail)
def decide_workflow_step(run_id: RunId, step_id: Identifier, form: Vote, actor: Actor, runtime: Runtime):
    actor.require(*AUTHOR_ROLES, "security_admin", "policy_admin", "approver")
    tenant_id = actor.tenant_id
    with _transaction(runtime, actor, write=True) as conn:
        row = _run(conn, run_id, actor)
        step = next((step for step in _steps(conn, run_id) if step["workflow_step"] == step_id), None)
        if step is None:
            raise HTTPException(404, "WORKFLOW_STEP_NOT_FOUND")
        if not step["approval_role"] or actor.role != step["approval_role"] or actor.id == row["requester_id"]:
            raise HTTPException(403, "WORKFLOW_APPROVER_NOT_AUTHORIZED")
        previous = conn.execute(
            "SELECT decision, fingerprint FROM runtime_workflow_approvals WHERE job_id = %s AND approver_id = %s",
            (step["id"], actor.id),
        ).fetchone()
        if previous:
            if previous != form.model_dump():
                raise HTTPException(409, "WORKFLOW_APPROVAL_IMMUTABLE")
            return _detail(conn, row, actor)
        if row["status"] != "running" or row["cancel_requested"] or step["status"] != "queued":
            raise HTTPException(409, "WORKFLOW_STEP_NOT_WAITING")
        fingerprint = _step_fingerprint(conn, tenant_id, step)
        if fingerprint is None or fingerprint != form.fingerprint:
            raise HTTPException(409, "WORKFLOW_APPROVAL_FINGERPRINT_MISMATCH")
        conn.execute(
            """
            INSERT INTO runtime_workflow_approvals (tenant_id, job_id, approver_id, fingerprint, decision)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (tenant_id, step["id"], actor.id, fingerprint, form.decision),
        )
        conn.execute("UPDATE runtime_jobs SET workflow_approval_hash = %s WHERE id = %s", (fingerprint, step["id"]))
        append_event(conn, tenant_id, actor.id, f"runtime.workflow.step.{form.decision}", step["id"],
                     {"run_id": run_id, "step": step_id, "fingerprint": fingerprint})
        if form.decision == "reject":
            conn.execute("UPDATE runtime_workflow_runs SET cancel_requested = true WHERE id = %s", (run_id,))
            cancel_pending(conn, tenant_id, run_id)
            settle_workflow(conn, tenant_id, run_id, actor.id)
        return _detail(conn, _run(conn, run_id, actor), actor)


@router.get("/workers", response_model=WorkerPage)
def list_runtime_workers(actor: Actor, runtime: Runtime, limit: Limit = 50, offset: Offset = 0):
    actor.require(*AUTHOR_ROLES, "security_admin", "auditor")
    with _transaction(runtime, actor) as conn:
        return {"items": conn.execute(
            """
            SELECT id, pool, registered_at, last_seen_at FROM runtime_workers
            WHERE last_seen_at > clock_timestamp() - interval '40 seconds'
            ORDER BY last_seen_at DESC, id LIMIT %s OFFSET %s
            """,
            (limit, offset),
        ).fetchall()}
