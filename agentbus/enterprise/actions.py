from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import HTTPException
from opentelemetry import trace
from psycopg.types.json import Jsonb

from .audit import append_event, digest_json, lock_organization
from .auth import IDENTIFIER_PATTERN, Principal, validate_current
from .billing import meter_dispatch
from .enforcement import reserve_dispatch_budget
from .models import ActionInput, ApprovalInput, CounterInput, Outcome
from .observations import OBSERVATION_INPUTS, OBSERVATION_OPERATIONS, Target, observe
from .policy import DeterministicPolicy, PolicyProvider, load_policy
from .scopes import check_agent_scope
from .reconciliation import complete_dispatch, counter_evidence, due_action, record_dispatch
from .telemetry import trace_context

COUNTER_OPERATION = "postgres.counter.set"
COUNTER_PREFIX = "counter:"
ACTION_STATES = {
    "ALLOW": "READY", "REQUIRE_ADDITIONAL_VERIFICATION": "READY",
    "REQUIRE_APPROVAL": "PENDING_APPROVAL", "DENY": "DENIED", "DEFER": "DEFERRED",
}
tracer = trace.get_tracer("syndra.enterprise.actions")


def agent_row(conn, agent_id: str) -> dict:
    row = conn.execute("SELECT * FROM agents WHERE id = %s", (agent_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Agent not found")
    return row


def action_row(conn, action_id: str) -> dict:
    row = conn.execute("SELECT * FROM actions WHERE id = %s", (action_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Action not found")
    return row


def reviewable_action(row: dict, *, include_arguments: bool = False) -> dict:
    hidden = {"tenant_id", "request_digest", "idempotency_key", "arguments"}
    data = {key: value for key, value in row.items() if key not in hidden}
    if include_arguments:
        data["arguments"] = row["arguments"]
    return data


def _agent_revision(conn, agent: dict) -> int:
    row = conn.execute("SELECT max(revision) AS revision FROM agent_revisions WHERE agent_id = %s", (agent["id"],)).fetchone()
    return row["revision"]


def _fingerprint(
    request_digest: str, principal_id: str, agent_revision: int, version: int, target: Target | None = None,
) -> str:
    fields = {
        "version": 1, "request": request_digest, "principal": principal_id,
        "agent_revision": agent_revision, "policy_version": version,
    }
    if target is not None:
        profile = target.model_dump()
        if target.repair is None:
            profile.pop("repair")
        fields["observer_digest"] = digest_json(profile)
    return digest_json(fields)


def _check_agent(principal: Principal, agent_id: str) -> None:
    principal.require("service_agent")
    if principal.agent_id != agent_id:
        raise HTTPException(404, "Agent not found")


def _increment_usage(conn, tenant_id: str, limit: int) -> None:
    row = conn.execute(
        """
        INSERT INTO monthly_usage (tenant_id,month,actions)
        VALUES (%s,date_trunc('month',clock_timestamp() AT TIME ZONE 'UTC')::date,1)
        ON CONFLICT (tenant_id,month) DO UPDATE SET actions = monthly_usage.actions + 1
        WHERE monthly_usage.actions < %s
        RETURNING actions
        """,
        (tenant_id, limit),
    ).fetchone()
    if row is None:
        raise HTTPException(429, "Organization action quota reached")


def _detect_repeated_denials(conn, principal: Principal, action_id: str, agent_id: str) -> None:
    rows = conn.execute(
        """
        SELECT id FROM actions
        WHERE agent_id = %s AND decision = 'DENY' AND created_at > clock_timestamp() - interval '10 minutes'
        ORDER BY created_at DESC LIMIT 3
        """,
        (agent_id,),
    ).fetchall()
    if len(rows) < 3 or conn.execute(
        """
        SELECT 1 FROM security_alerts WHERE agent_id = %s AND rule = 'repeated_denials'
          AND created_at > clock_timestamp() - interval '10 minutes' LIMIT 1
        """,
        (agent_id,),
    ).fetchone():
        return
    alert_id = uuid4().hex
    conn.execute(
        "INSERT INTO security_alerts (tenant_id,id,agent_id,action_id,severity,rule) VALUES (%s,%s,%s,%s,'MEDIUM','repeated_denials')",
        (principal.tenant_id, alert_id, agent_id, action_id),
    )
    append_event(conn, principal.tenant_id, "control-plane", "security.alert.opened", alert_id,
                 {"agent_id": agent_id, "action_id": action_id, "rule": "repeated_denials"})


class ActionService:
    def __init__(self, db, policy: PolicyProvider | None = None, *, observers: dict | None = None):
        self.db = db
        self.policy = policy or DeterministicPolicy()
        self.observers = observers or {}

    def _observer(self, tenant: str, operation: str, resource: str) -> Target | None:
        kind = OBSERVATION_OPERATIONS.get(operation)
        namespace, _, name = resource.partition(":")
        return self.observers.get((tenant, namespace, name)) if kind == namespace else None

    def _resolve(self, conn, action: ActionInput, *, version: int | None = None) -> tuple[dict, dict]:
        agent = agent_row(conn, action.agent_id)
        active_version, rules = load_policy(conn, version)
        if version is not None and active_version != version:
            raise HTTPException(404, "Policy version not found")
        with tracer.start_as_current_span("syndra.policy.evaluate") as span:
            decision = self.policy.evaluate(active_version, rules, agent, action).public()
            span.set_attribute("syndra.policy.decision", decision["effect"])
            return agent, decision

    def evaluate(self, principal: Principal, action: ActionInput, *, version: int | None = None) -> dict:
        if principal.role == "service_agent":
            _check_agent(principal, action.agent_id)
            if version is not None:
                raise HTTPException(403, "Historical simulation requires organization permissions")
        else:
            principal.require("owner", "admin", "security_admin", "policy_admin", "developer", "operator", "auditor")
        with self.db.transaction(principal.tenant_id) as conn:
            agent, decision = self._resolve(conn, action, version=version)
            check_agent_scope(conn, principal, agent)
            return decision

    def create(self, principal: Principal, action: ActionInput) -> dict:
        _check_agent(principal, action.agent_id)
        request_digest = digest_json(action.model_dump(exclude={"idempotency_key"}))
        tenant = principal.tenant_id
        with self.db.transaction(tenant) as conn:
            organization = lock_organization(conn, tenant)
            validate_current(conn, principal)
            old = conn.execute(
                "SELECT * FROM actions WHERE initiator_id = %s AND idempotency_key = %s",
                (principal.id, action.idempotency_key),
            ).fetchone()
            if old is not None:
                if old["request_digest"] != request_digest:
                    raise HTTPException(409, "Idempotency key is already bound to a different action")
                return reviewable_action(old)
            agent, decision = self._resolve(conn, action)
            _increment_usage(conn, tenant, organization["monthly_action_limit"])
            action_id = uuid4().hex
            version = decision["policy_version"]
            target = self._observer(tenant, action.operation, action.resource)
            fingerprint = _fingerprint(request_digest, principal.id, _agent_revision(conn, agent), version, target)
            state = ACTION_STATES[decision["effect"]]
            expires_at = datetime.now(timezone.utc) + timedelta(hours=1) if state == "PENDING_APPROVAL" else None
            row = conn.execute(
                """
                INSERT INTO actions
                  (tenant_id,id,agent_id,initiator_id,operation,resource,arguments,idempotency_key,request_digest,
                   fingerprint,policy_version,decision,decision_details,approval_expires_at,state)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *
                """,
                (tenant, action_id, action.agent_id, principal.id, action.operation, action.resource, Jsonb(action.arguments),
                 action.idempotency_key, request_digest, fingerprint, version, decision["effect"], Jsonb(decision), expires_at, state),
            ).fetchone()
            conn.execute("UPDATE agents SET last_seen_at = clock_timestamp() WHERE id = %s", (action.agent_id,))
            append_event(conn, tenant, principal.id, "action.submitted", action_id, {
                "agent_id": action.agent_id, "policy_version": version, "decision": decision["effect"], "fingerprint": fingerprint,
            })
            if decision["effect"] == "DENY":
                _detect_repeated_denials(conn, principal, action_id, action.agent_id)
            return reviewable_action(row)

    def _recheck(self, conn, row: dict) -> dict:
        agent = agent_row(conn, row["agent_id"])
        version, _ = load_policy(conn)
        target = self._observer(row["tenant_id"], row["operation"], row["resource"])
        fingerprint = _fingerprint(row["request_digest"], row["initiator_id"], _agent_revision(conn, agent), version, target)
        if not agent["enabled"] or fingerprint != row["fingerprint"]:
            raise HTTPException(409, "Agent or policy changed. Submit a new action for review")
        if row["approval_expires_at"] and row["approval_expires_at"] <= datetime.now(timezone.utc):
            raise HTTPException(409, "Approvals have expired. Submit a new action for review")
        return agent

    @staticmethod
    def _approvals(conn, action_id: str) -> list[dict]:
        return conn.execute(
            """
            SELECT a.actor_id,a.actor_role,a.stage,a.decision,a.reason,a.fingerprint,a.created_at,
                   (p.enabled AND p.role = a.actor_role AND (s.principal_id IS NULL OR
                     (s.project = g.project AND (s.environment IS NULL OR s.environment = g.environment)))) AS active
            FROM approvals a JOIN principals p ON (p.tenant_id,p.id) = (a.tenant_id,a.actor_id)
            JOIN actions r ON (r.tenant_id,r.id) = (a.tenant_id,a.action_id)
            JOIN agents g ON (g.tenant_id,g.id) = (r.tenant_id,r.agent_id)
            LEFT JOIN principal_resource_scopes s ON (s.tenant_id,s.principal_id) = (a.tenant_id,a.actor_id)
            WHERE a.action_id = %s ORDER BY a.stage,a.created_at
            """,
            (action_id,),
        ).fetchall()

    @staticmethod
    def _next_stage(stages: list[dict], approvals: list[dict]) -> int | None:
        for stage, rule in enumerate(stages):
            valid = [
                item for item in approvals
                if item["stage"] == stage and item["actor_role"] == rule["role"]
                and item["decision"] == "approve" and item["active"]
            ]
            if len(valid) < rule["count"]:
                return stage
        return None

    def approve(self, principal: Principal, action_id: str, approval: ApprovalInput) -> dict:
        with self.db.transaction(principal.tenant_id) as conn:
            lock_organization(conn, principal.tenant_id)
            validate_current(conn, principal)
            row = action_row(conn, action_id)
            if row["state"] not in ("PENDING_APPROVAL", "READY") or row["decision"] != "REQUIRE_APPROVAL":
                raise HTTPException(409, "Action is not awaiting an approval")
            if row["initiator_id"] == principal.id or principal.role == "service_agent":
                raise HTTPException(403, "The initiating identity cannot approve the action")
            agent = self._recheck(conn, row)
            check_agent_scope(conn, principal, agent)
            existing = self._approvals(conn, action_id)
            stages = row["decision_details"]["approval_stages"]
            stage = self._next_stage(stages, existing)
            if stage is None:
                raise HTTPException(409, "Approval chain is complete")
            if stages[stage]["role"] != principal.role:
                raise HTTPException(403, "This approval stage requires a different role")
            if any(item["actor_id"] == principal.id for item in existing):
                raise HTTPException(409, "Each approver can vote once per action")
            conn.execute(
                """
                INSERT INTO approvals (tenant_id,action_id,actor_id,actor_role,stage,decision,reason,fingerprint)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                """,
                (principal.tenant_id, action_id, principal.id, principal.role, stage,
                 approval.decision, approval.reason, row["fingerprint"]),
            )
            if approval.decision == "reject":
                state = "CANCELLED"
            else:
                state = "READY" if self._next_stage(stages, self._approvals(conn, action_id)) is None else "PENDING_APPROVAL"
            row = conn.execute("UPDATE actions SET state = %s WHERE id = %s RETURNING *", (state, action_id)).fetchone()
            append_event(conn, principal.tenant_id, principal.id, "action.approval", action_id,
                         {"stage": stage, "decision": approval.decision, "fingerprint": row["fingerprint"]})
            return reviewable_action(row)

    def get(self, principal: Principal, action_id: str) -> dict:
        with self.db.transaction(principal.tenant_id) as conn:
            row = action_row(conn, action_id)
            if principal.role == "service_agent":
                _check_agent(principal, row["agent_id"])
                if row["initiator_id"] != principal.id:
                    raise HTTPException(404, "Action not found")
            check_agent_scope(conn, principal, agent_row(conn, row["agent_id"]))
            member_roles = {stage["role"] for stage in row["decision_details"]["approval_stages"]}
            exact_review = principal.role in member_roles | {"owner", "security_admin", "service_agent"}
            result = reviewable_action(row, include_arguments=exact_review)
            result["reconciliation"] = conn.execute(
                "SELECT channel,available_at,processed_at FROM action_reconciliation_outbox WHERE action_id = %s",
                (action_id,),
            ).fetchone()
            if exact_review:
                result["approvals"] = self._approvals(conn, action_id)
            return result

    def cancel(self, principal: Principal, action_id: str) -> dict:
        with self.db.transaction(principal.tenant_id) as conn:
            lock_organization(conn, principal.tenant_id)
            validate_current(conn, principal)
            row = action_row(conn, action_id)
            if principal.role == "service_agent":
                if (row["agent_id"], row["initiator_id"]) != (principal.agent_id, principal.id):
                    raise HTTPException(404, "Action not found")
            else:
                principal.require("owner", "admin", "operator", "security_admin")
                check_agent_scope(conn, principal, agent_row(conn, row["agent_id"]))
            if row["state"] not in ("READY", "PENDING_APPROVAL"):
                raise HTTPException(409, "Only undispatched actions can be cancelled")
            updated = conn.execute(
                """
                UPDATE actions SET state = 'CANCELLED', verification_state = 'CANCELLED_BEFORE_EFFECT',
                    finished_at = clock_timestamp() WHERE id = %s RETURNING *
                """,
                (action_id,),
            ).fetchone()
            append_event(conn, principal.tenant_id, principal.id, "action.cancelled", action_id, {})
            return reviewable_action(updated)

    def dispatch(self, principal: Principal, action_id: str, *, channel: str) -> dict:
        with self.db.transaction(principal.tenant_id) as conn:
            return self._dispatch(conn, principal, action_id, channel=channel)

    def _dispatch(
        self, conn, principal: Principal, action_id: str, *, channel: str, workflow_job_id: str | None = None,
    ) -> dict:
        tenant = principal.tenant_id
        organization = lock_organization(conn, tenant)
        validate_current(conn, principal)
        if organization["action_lockdown"]:
            raise HTTPException(423, "Organization action dispatch is locked down")
        row = action_row(conn, action_id)
        _check_agent(principal, row["agent_id"])
        if row["initiator_id"] != principal.id:
            raise HTTPException(404, "Action not found")
        if row["operation"] == COUNTER_OPERATION:
            expected_channel = "counter"
        elif row["operation"] in OBSERVATION_OPERATIONS:
            expected_channel = "observer"
        else:
            expected_channel = "mcp" if row["resource"].startswith("mcp:") else "external"
        if channel != expected_channel:
            raise HTTPException(403, "Action is bound to a different enforcement channel")
        if channel == "counter":
            active = conn.execute(
                """
                SELECT b.job_id FROM runtime_counter_actions b
                JOIN runtime_jobs j ON (j.tenant_id, j.id) = (b.tenant_id, b.job_id)
                WHERE b.tenant_id = %s AND b.action_id = %s AND j.status IN ('queued', 'running')
                """,
                (tenant, action_id),
            ).fetchone()
            if (active["job_id"] if active else None) != workflow_job_id:
                raise HTTPException(409, "Action is reserved by a workflow")
        if row["state"] != "READY":
            raise HTTPException(409, "Action has no current dispatch permit")
        agent = self._recheck(conn, row)
        if row["decision_details"]["require_verification"] and channel not in ("counter", "observer"):
            raise HTTPException(409, "This enforcement channel has no independent observer")
        if self._next_stage(row["decision_details"]["approval_stages"], self._approvals(conn, action_id)) is not None:
            raise HTTPException(409, "The approval chain is no longer valid")
        reserve_dispatch_budget(conn, agent, row["operation"])
        meter_dispatch(conn, tenant)
        row = conn.execute(
            "UPDATE actions SET state = 'DISPATCHED', dispatched_at = clock_timestamp() WHERE id = %s RETURNING *",
            (action_id,),
        ).fetchone()
        record_dispatch(conn, row, channel)
        append_event(conn, tenant, principal.id, "action.dispatch_permitted", action_id, {"channel": channel})
        return row

    def complete(
        self, tenant: str, action_id: str, *, actor_id: str, reported: dict, outcome: Outcome,
        observation: dict | None = None, principal: Principal | None = None,
    ) -> dict:
        if principal is not None:
            principal.require("service_agent")
        with self.db.transaction(tenant) as conn:
            lock_organization(conn, tenant)
            if principal is not None:
                validate_current(conn, principal)
            row = action_row(conn, action_id)
            if principal is not None:
                if row["initiator_id"] != principal.id or row["agent_id"] != principal.agent_id:
                    raise HTTPException(404, "Action not found")
                if row["resource"].startswith("mcp:") or row["operation"] in {COUNTER_OPERATION, *OBSERVATION_OPERATIONS}:
                    raise HTTPException(403, "Only the enforcement service may complete this action")
            return self._complete(conn, row, actor_id=actor_id, reported=reported, outcome=outcome, observation=observation)

    @staticmethod
    def _complete(
        conn, row: dict, *, actor_id: str, reported: dict, outcome: Outcome, observation: dict | None = None,
    ) -> dict:
        if row["state"] != "DISPATCHED":
            raise HTTPException(409, "Only a dispatched action may be completed")
        safe_report = _report_metadata(reported)
        action_id = row["id"]
        row = conn.execute(
            """
            UPDATE actions SET state = 'COMPLETED', verification_state = %s, reported_result = %s,
                observation = %s, finished_at = clock_timestamp()
            WHERE id = %s RETURNING *
            """,
            (outcome, Jsonb(safe_report), Jsonb(observation) if observation else None, action_id),
        ).fetchone()
        complete_dispatch(conn, action_id)
        append_event(conn, row["tenant_id"], actor_id, "action.completed", action_id,
                     {"outcome": outcome, "report_digest": safe_report["digest"]})
        return reviewable_action(row)

    def reconcile_due(self, tenant: str) -> bool:
        with self.db.transaction(tenant) as conn:
            job = due_action(conn)
            if job is None:
                return False
            lock_organization(conn, tenant)
            row = action_row(conn, job["action_id"])
            if row["state"] != "DISPATCHED":
                complete_dispatch(conn, row["id"])
                return False
            carrier = {"traceparent": job["traceparent"]} if job["traceparent"] else {}
            with tracer.start_as_current_span("syndra.verification.reconcile", context=trace_context.extract(carrier)) as span:
                span.set_attribute("syndra.verification.channel", job["channel"])
                if job["channel"] == "counter":
                    form = CounterInput.model_validate(row["arguments"])
                    outcome, evidence = counter_evidence(conn, row["id"], row["resource"], form, applied=None)
                else:
                    outcome = "UNCERTAIN"
                    evidence = {"version": 1, "source": "dispatch.timeout", "channel": job["channel"]}
                span.set_attribute("syndra.verification.outcome", outcome)
                self._complete(conn, row, actor_id="reconciliation-worker", reported={"recovered": True},
                               outcome=outcome, observation=evidence)
            return True

    def execute(self, principal: Principal, action_id: str) -> dict:
        action = self.get(principal, action_id)
        operation = action["operation"]
        if operation == COUNTER_OPERATION:
            return self._execute_counter(principal, action_id, action)
        if operation not in OBSERVATION_OPERATIONS:
            raise HTTPException(422, "Action does not target a supported platform adapter")
        target = self._observer(principal.tenant_id, operation, action["resource"])
        if target is None:
            raise HTTPException(404, "Observation target is unavailable")
        expected = OBSERVATION_INPUTS[target.kind]
        try:
            args = expected.model_validate(action["arguments"])
        except ValueError:
            raise HTTPException(422, "Action expectations do not match the target schema") from None
        self.dispatch(principal, action_id, channel="observer")
        with tracer.start_as_current_span("syndra.verification.observe") as span:
            outcome, evidence = observe(target, args)
            span.set_attribute("syndra.verification.outcome", outcome)
        return self.complete(
            principal.tenant_id, action_id, actor_id="reference-observer",
            reported={"adapter": target.kind}, outcome=outcome,
            observation={"version": 1, "observed_at": datetime.now(timezone.utc).isoformat(), **evidence},
        )

    def _execute_counter(self, principal: Principal, action_id: str, action: dict) -> dict:
        with self.db.transaction(principal.tenant_id) as conn:
            form, applied = self.apply_counter(conn, principal, action_id, action)
        return self._observe_counter(principal.tenant_id, action_id, action["resource"], form, applied=applied)

    @staticmethod
    def counter_form(action: dict) -> CounterInput:
        try:
            form = CounterInput.model_validate(action.get("arguments"))
        except ValueError:
            raise HTTPException(422, "Counter action requires expected_revision and value") from None
        if action["operation"] != COUNTER_OPERATION or not re.fullmatch(COUNTER_PREFIX + IDENTIFIER_PATTERN, action["resource"]):
            raise HTTPException(422, "Action does not target a supported counter")
        return form

    def apply_counter(
        self, conn, principal: Principal, action_id: str, action: dict, *, workflow_job_id: str | None = None,
    ) -> tuple[CounterInput, bool]:
        form = self.counter_form(action)
        resource = action["resource"]
        with tracer.start_as_current_span("syndra.connector.counter.apply"):
            self._dispatch(conn, principal, action_id, channel="counter", workflow_job_id=workflow_job_id)
            if form.expected_revision == 0:
                cursor = conn.execute(
                    """
                    INSERT INTO verification_counters (tenant_id,resource,value,revision,last_action_id)
                    VALUES (%s,%s,%s,1,%s) ON CONFLICT DO NOTHING
                    """,
                    (principal.tenant_id, resource, form.value, action_id),
                )
            else:
                cursor = conn.execute(
                    """
                    UPDATE verification_counters SET value = %s, revision = revision + 1, last_action_id = %s
                    WHERE resource = %s AND revision = %s
                    """,
                    (form.value, action_id, resource, form.expected_revision),
                )
            return form, cursor.rowcount == 1

    def reconcile_counter(self, principal: Principal, action_id: str) -> dict:
        if principal.role != "service_agent":
            principal.require("owner", "admin", "operator", "security_admin")
        with self.db.transaction(principal.tenant_id) as conn:
            row = action_row(conn, action_id)
            if principal.role == "service_agent" and (
                row["initiator_id"] != principal.id or row["agent_id"] != principal.agent_id
            ):
                raise HTTPException(404, "Action not found")
            if row["state"] != "DISPATCHED" or row["operation"] != COUNTER_OPERATION:
                raise HTTPException(409, "No dispatched counter action to reconcile")
            form = CounterInput.model_validate(row["arguments"])
        return self._observe_counter(principal.tenant_id, action_id, row["resource"], form, applied=None)

    def _observe_counter(
        self, tenant: str, action_id: str, resource: str, form: CounterInput, *, applied: bool | None,
    ) -> dict:
        with self.db.transaction(tenant) as conn:
            lock_organization(conn, tenant)
            return self.observe_counter_locked(conn, action_row(conn, action_id), form, applied=applied)

    @staticmethod
    def observe_counter_locked(conn, row: dict, form: CounterInput, *, applied: bool | None) -> dict:
        if row["state"] == "COMPLETED":
            return reviewable_action(row)
        if row["state"] != "DISPATCHED":
            raise HTTPException(409, "Counter action has not been dispatched")
        with tracer.start_as_current_span("syndra.verification.counter.observe") as span:
            outcome, evidence = counter_evidence(conn, row["id"], row["resource"], form, applied=applied)
            span.set_attribute("syndra.verification.outcome", outcome)
            return ActionService._complete(
                conn, row, actor_id="counter-observer", reported={"applied": applied},
                outcome=outcome, observation=evidence,
            )


def _report_metadata(reported: dict) -> dict:
    try:
        digest = digest_json(reported)
    except (ValueError, TypeError, RecursionError):
        raise HTTPException(422, "Reported result must be finite JSON") from None
    return {
        "digest": digest,
        **{key: reported[key] for key in ("applied", "upstream_reported_error", "is_error") if type(reported.get(key)) is bool},
    }
