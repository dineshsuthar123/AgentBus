from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import HTTPException
from opentelemetry import trace
from psycopg.types.json import Jsonb

from .audit import append_event, digest_json, lock_organization
from .auth import IDENTIFIER_PATTERN, Principal, validate_current
from .authority import (
    dispatch_authority, dispatch_epoch, live_authority, lock_shared_organization, verified_effect_epoch_current,
)
from .billing import meter_dispatch
from .effects import (
    EFFECT_CHANNEL, EFFECT_OPERATIONS, EffectCatalog, EffectProbe, Observation, PreDispatchConflict, VerifiedEffectConnector,
    claim_probe, record_intent, release_probe, resolve_connector, start_dispatch, unknown_observation,
)
from .enforcement import reserve_dispatch_budget
from .models import ActionInput, ApprovalInput, CounterInput, Outcome, Rule
from .observations import OBSERVATION_INPUTS, OBSERVATION_OPERATIONS, Target, observe
from .policy import DeterministicPolicy, PolicyProvider, load_policy
from .scopes import check_agent_scope
from .reconciliation import complete_dispatch, counter_evidence, due_action, record_dispatch
from .telemetry import measure_phase, trace_context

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


def action_row(conn, action_id: str, *, lock: bool = False) -> dict:
    if lock:
        with measure_phase("db.action_authority_lock"):
            row = conn.execute("SELECT * FROM actions WHERE id = %s FOR UPDATE", (action_id,)).fetchone()
    else:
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


def _submission_by_key(conn, principal: Principal, action: ActionInput, request_digest: str) -> dict | None:
    previous = conn.execute(
        "SELECT * FROM actions WHERE initiator_id = %s AND idempotency_key = %s",
        (principal.id, action.idempotency_key),
    ).fetchone()
    if previous is not None and previous["request_digest"] != request_digest:
        raise HTTPException(409, "Idempotency key is already bound to a different action")
    return previous


def _action_inputs(conn, agent_id: str) -> tuple[dict, int, list[Rule], int]:
    """Read one fresh fingerprint snapshot inside the existing authority barrier."""
    row = conn.execute(
        """
        SELECT a.*, p.version AS policy_version, p.rules AS policy_rules,
               (SELECT max(r.revision) FROM agent_revisions r
                WHERE r.tenant_id = a.tenant_id AND r.agent_id = a.id) AS agent_revision
        FROM agents a
        LEFT JOIN LATERAL (
            SELECT version, rules FROM policy_versions
            WHERE tenant_id = a.tenant_id ORDER BY version DESC LIMIT 1
        ) p ON true
        WHERE a.id = %s
        """,
        (agent_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "Agent not found")
    revision = row.pop("agent_revision")
    if revision is None:
        raise HTTPException(409, "Agent revision unavailable")
    version = row.pop("policy_version")
    rules = row.pop("policy_rules")
    return row, version or 0, [] if version is None else [Rule.model_validate(rule) for rule in rules], revision


def _fingerprint(
    request_digest: str, principal_id: str, agent_revision: int, version: int, target: Target | None = None,
    effect_connector_digest: str | None = None,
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
    if effect_connector_digest is not None:
        fields["effect_connector_digest"] = effect_connector_digest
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
    def __init__(
        self, db, policy: PolicyProvider | None = None, *, observers: dict | None = None,
        effect_connectors: EffectCatalog | None = None,
    ):
        self.db = db
        self.policy = policy or DeterministicPolicy()
        self.observers = observers or {}
        self.effect_connectors = effect_connectors or {}

    def effect_connector_inventory(self, principal: Principal) -> dict:
        return {"items": [connector.capability() for (tenant, _), connector in sorted(self.effect_connectors.items())
                          if tenant == principal.tenant_id and principal.role != "service_agent"]}

    def _verified_connector(self, tenant: str, operation: str, resource: str, arguments: dict) -> VerifiedEffectConnector:
        target = resolve_connector(self.effect_connectors, tenant, resource, operation)
        if target is None:
            raise HTTPException(404, "Verified connector or resource is unavailable")
        try:
            target.validate(resource, arguments)
        except ValueError:
            raise HTTPException(422, "Verified connector arguments do not match the capability schema") from None
        return target

    def _observer(self, tenant: str, operation: str, resource: str) -> Target | None:
        kind = OBSERVATION_OPERATIONS.get(operation)
        namespace, _, name = resource.partition(":")
        return self.observers.get((tenant, namespace, name)) if kind == namespace else None

    def _resolve(self, action: ActionInput, agent: dict, active_version: int, rules: list[Rule]) -> dict:
        with tracer.start_as_current_span("syndra.policy.evaluate") as span:
            decision = self.policy.evaluate(active_version, rules, agent, action).public()
            if action.operation in EFFECT_OPERATIONS:
                self._verified_connector(agent["tenant_id"], action.operation, action.resource, action.arguments)
                if decision["effect"] in ("ALLOW", "REQUIRE_ADDITIONAL_VERIFICATION"):
                    decision.update(effect="DEFER", decision="DEFER",
                                    reason="A verified write requires an explicit approval policy")
                if decision["effect"] == "REQUIRE_APPROVAL":
                    decision["require_verification"] = True
            span.set_attribute("syndra.policy.decision", decision["effect"])
            return decision

    def evaluate(self, principal: Principal, action: ActionInput, *, version: int | None = None) -> dict:
        if principal.role == "service_agent":
            _check_agent(principal, action.agent_id)
            if version is not None:
                raise HTTPException(403, "Historical simulation requires organization permissions")
        else:
            principal.require("owner", "admin", "security_admin", "policy_admin", "developer", "operator", "auditor")
        with self.db.transaction(principal.tenant_id) as conn:
            agent = agent_row(conn, action.agent_id)
            active_version, rules = load_policy(conn, version)
            if version is not None and active_version != version:
                raise HTTPException(404, "Policy version not found")
            decision = self._resolve(action, agent, active_version, rules)
            check_agent_scope(conn, principal, agent)
            return decision

    def create(self, principal: Principal, action: ActionInput) -> dict:
        _check_agent(principal, action.agent_id)
        request_digest = digest_json(action.model_dump(exclude={"idempotency_key"}))
        tenant = principal.tenant_id
        with self.db.transaction(tenant) as conn:
            organization = live_authority(conn, principal, shared=True)
            previous = _submission_by_key(conn, principal, action, request_digest)
            if previous is not None:
                return reviewable_action(previous)
            agent, active_version, rules, revision = _action_inputs(conn, action.agent_id)
            decision = self._resolve(action, agent, active_version, rules)
            action_id = uuid4().hex
            version = decision["policy_version"]
            target = self._observer(tenant, action.operation, action.resource)
            effect = resolve_connector(self.effect_connectors, tenant, action.resource, action.operation) if action.operation in EFFECT_OPERATIONS else None
            fingerprint = _fingerprint(
                request_digest, principal.id, revision, version, target,
                effect.profile_digest if effect is not None else None,
            )
            state = ACTION_STATES[decision["effect"]]
            expires_at = datetime.now(timezone.utc) + timedelta(hours=1) if state == "PENDING_APPROVAL" else None
            row = conn.execute(
                """
                INSERT INTO actions
                  (tenant_id,id,agent_id,initiator_id,operation,resource,arguments,idempotency_key,request_digest,
                   fingerprint,policy_version,decision,decision_details,approval_expires_at,state)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (tenant_id, initiator_id, idempotency_key) DO NOTHING
                RETURNING *
                """,
                (tenant, action_id, action.agent_id, principal.id, action.operation, action.resource, Jsonb(action.arguments),
                 action.idempotency_key, request_digest, fingerprint, version, decision["effect"], Jsonb(decision), expires_at, state),
            ).fetchone()
            if row is None:
                previous = _submission_by_key(conn, principal, action, request_digest)
                if previous is None:
                    raise RuntimeError("Committed action idempotency winner is unavailable")
                return reviewable_action(previous)
            with measure_phase("db.action_creation_quota"):
                _increment_usage(conn, tenant, organization["monthly_action_limit"])
            with measure_phase("db.agent_last_seen_lock"):
                conn.execute("UPDATE agents SET last_seen_at = clock_timestamp() WHERE id = %s", (action.agent_id,))
            append_event(conn, tenant, principal.id, "action.submitted", action_id, {
                "agent_id": action.agent_id, "policy_version": version, "decision": decision["effect"], "fingerprint": fingerprint,
            })
            if decision["effect"] == "DENY":
                _detect_repeated_denials(conn, principal, action_id, action.agent_id)
            return reviewable_action(row)

    def _recheck(self, conn, row: dict) -> dict:
        agent, version, _, revision = _action_inputs(conn, row["agent_id"])
        target = self._observer(row["tenant_id"], row["operation"], row["resource"])
        effect = resolve_connector(self.effect_connectors, row["tenant_id"], row["resource"], row["operation"]) if row["operation"] in EFFECT_OPERATIONS else None
        fingerprint = _fingerprint(
            row["request_digest"], row["initiator_id"], revision, version, target,
            effect.profile_digest if effect is not None else None,
        )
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
                   (p.enabled AND p.role = a.actor_role
                     AND principal_resource_permitted(a.tenant_id,a.actor_id,g.project,g.environment)) AS active
            FROM approvals a JOIN principals p ON (p.tenant_id,p.id) = (a.tenant_id,a.actor_id)
            JOIN actions r ON (r.tenant_id,r.id) = (a.tenant_id,a.action_id)
            JOIN agents g ON (g.tenant_id,g.id) = (r.tenant_id,r.agent_id)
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
            check_agent_scope(conn, principal, agent_row(conn, row["agent_id"]))
            if row["state"] not in ("PENDING_APPROVAL", "READY") or row["decision"] != "REQUIRE_APPROVAL":
                raise HTTPException(409, "Action is not awaiting an approval")
            if row["initiator_id"] == principal.id or principal.role == "service_agent":
                raise HTTPException(403, "The initiating identity cannot approve the action")
            self._recheck(conn, row)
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
            if row["operation"] in EFFECT_OPERATIONS and result["reconciliation"] is not None:
                result["effect"] = conn.execute(
                    """
                    SELECT e.connector_id,e.connector_revision,e.operation_id,e.deadline_at,o.verification_dispatched_at
                    FROM verified_effect_intents e JOIN action_reconciliation_outbox o
                      ON (e.tenant_id, e.action_id) = (o.tenant_id, o.action_id)
                    WHERE e.tenant_id = %s AND e.action_id = %s
                    """,
                    (principal.tenant_id, action_id),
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
                if row["state"] == "DISPATCHED" and row["operation"] in EFFECT_OPERATIONS and conn.execute(
                    """
                    SELECT 1 FROM action_reconciliation_outbox WHERE action_id = %s AND channel = 'verified_effect'
                    AND processed_at IS NULL AND verification_dispatched_at IS NULL
                    """,
                    (action_id,),
                ).fetchone():
                    return self._complete(
                        conn, row, actor_id=principal.id, reported={"cancelled": True},
                        outcome="CANCELLED_BEFORE_EFFECT",
                        observation={"version": 2, "source": "dispatch.marker", "reason": "operator_cancelled"},
                    )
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
            return self._dispatch(
                conn, principal, action_id, channel=channel,
                shared_authority=channel in ("external", "mcp", "observer"),
            )

    def _dispatch(
        self, conn, principal: Principal, action_id: str, *, channel: str, workflow_job_id: str | None = None,
        effect_connector: VerifiedEffectConnector | None = None, shared_authority: bool = False,
    ) -> dict:
        tenant = principal.tenant_id
        dispatch_authority(conn, principal, shared=shared_authority)
        row = action_row(conn, action_id, lock=shared_authority)
        _check_agent(principal, row["agent_id"])
        if row["initiator_id"] != principal.id:
            raise HTTPException(404, "Action not found")
        if row["operation"] == COUNTER_OPERATION:
            expected_channel = "counter"
        elif row["operation"] in EFFECT_OPERATIONS:
            expected_channel = EFFECT_CHANNEL
        elif row["operation"] in OBSERVATION_OPERATIONS:
            expected_channel = "observer"
        else:
            expected_channel = "mcp" if row["resource"].startswith("mcp:") else "external"
        if channel != expected_channel or (channel == EFFECT_CHANNEL and effect_connector is None):
            raise HTTPException(403, "Action is bound to a different enforcement channel")
        if channel in ("counter", EFFECT_CHANNEL):
            bindings = "runtime_counter_actions" if channel == "counter" else "runtime_verified_effect_actions"
            active = conn.execute(
                f"""
                SELECT b.job_id FROM {bindings} b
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
        if row["decision_details"]["require_verification"] and channel not in ("counter", "observer", EFFECT_CHANNEL):
            raise HTTPException(409, "This enforcement channel has no independent observer")
        if channel == EFFECT_CHANNEL and row["decision"] != "REQUIRE_APPROVAL":
            raise HTTPException(409, "A verified write requires an explicit approval policy")
        if self._next_stage(row["decision_details"]["approval_stages"], self._approvals(conn, action_id)) is not None:
            raise HTTPException(409, "The approval chain is no longer valid")
        reserve_dispatch_budget(conn, agent, row["operation"])
        meter_dispatch(conn, tenant)
        row = conn.execute(
            """
            UPDATE actions SET state = 'DISPATCHED', dispatched_at = clock_timestamp()
            WHERE id = %s AND state = 'READY'
              AND (approval_expires_at IS NULL OR approval_expires_at > clock_timestamp())
            RETURNING *
            """,
            (action_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(409, "Action has no current dispatch permit")
        if channel != EFFECT_CHANNEL:
            record_dispatch(conn, row, channel)
        append_event(conn, tenant, principal.id, "action.dispatch_permitted", action_id, {
            "channel": channel, "authority_epoch": dispatch_epoch(conn, tenant),
        })
        return row

    def complete(
        self, tenant: str, action_id: str, *, actor_id: str, reported: dict, outcome: Outcome,
        observation: dict | None = None, principal: Principal | None = None,
    ) -> dict:
        if principal is not None:
            principal.require("service_agent")
        with self.db.transaction(tenant) as conn:
            if principal is not None:
                live_authority(conn, principal, shared=True)
            else:
                lock_shared_organization(conn, tenant)
            row = action_row(conn, action_id, lock=True)
            if principal is not None:
                if row["initiator_id"] != principal.id or row["agent_id"] != principal.agent_id:
                    raise HTTPException(404, "Action not found")
                if (row["resource"].startswith("mcp:") or row["operation"] in EFFECT_OPERATIONS
                        or row["operation"] in {COUNTER_OPERATION, *OBSERVATION_OPERATIONS}):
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
        details = {"outcome": outcome, "report_digest": safe_report["digest"]}
        if row["operation"] in EFFECT_OPERATIONS and observation is not None:
            details["observation_digest"] = digest_json(observation)
        append_event(conn, row["tenant_id"], actor_id, "action.completed", action_id, details)
        return reviewable_action(row)

    def reconcile_due(self, tenant: str) -> bool:
        with self.db.transaction(tenant) as conn:
            job = due_action(conn)
            if job is None:
                return False
            if job["channel"] != EFFECT_CHANNEL:
                return self._reconcile_legacy(conn, tenant, job)
            probe = claim_probe(conn, tenant, job["action_id"])
        if probe is None:
            return False
        self._observe_prepared_effect(probe)
        return True

    def _reconcile_legacy(self, conn, tenant: str, job: dict) -> bool:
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
        if operation in EFFECT_OPERATIONS:
            with self.db.transaction(principal.tenant_id) as conn:
                probe = self.prepare_verified_effect(conn, principal, action_id)
            return self.execute_prepared_effect(probe, principal)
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

    def prepare_verified_effect(
        self, conn, principal: Principal, action_id: str, *, workflow_job_id: str | None = None,
    ) -> EffectProbe:
        """Persist approval and the irreversible boundary's identity alongside its outbox."""
        row = action_row(conn, action_id)
        _check_agent(principal, row["agent_id"])
        if row["initiator_id"] != principal.id:
            raise HTTPException(404, "Action not found")
        if row["operation"] not in EFFECT_OPERATIONS:
            raise HTTPException(409, "Action has no verified connector")
        connector = self._verified_connector(principal.tenant_id, row["operation"], row["resource"], row["arguments"])
        row = self._dispatch(conn, principal, action_id, channel=EFFECT_CHANNEL,
                             workflow_job_id=workflow_job_id, effect_connector=connector)
        return record_intent(conn, row, connector, workflow_job_id)

    def _pinned_effect(self, probe: EffectProbe) -> VerifiedEffectConnector | None:
        target = resolve_connector(self.effect_connectors, probe.tenant_id, probe.resource, probe.operation)
        if target is None or target.profile_digest != probe.connector_digest:
            return None
        return target

    def execute_prepared_effect(
        self, probe: EffectProbe, principal: Principal, *, workflow_guard: Callable | None = None,
    ) -> dict:
        """Consume the single-use permit under live authority, then perform HTTP outside the transaction."""
        with self.db.transaction(principal.tenant_id) as conn:
            organization = lock_organization(conn, principal.tenant_id)
            validate_current(conn, principal)
            row = action_row(conn, probe.action_id)
            _check_agent(principal, row["agent_id"])
            if row["initiator_id"] != principal.id or principal.tenant_id != probe.tenant_id:
                raise HTTPException(404, "Action not found")
            if row["state"] == "COMPLETED":
                return reviewable_action(row)
            connector = self._pinned_effect(probe)
            if (row["state"] != "DISPATCHED" or row["fingerprint"] != probe.approval_fingerprint or connector is None
                    or (row["operation"], row["resource"], row["arguments"]) != (probe.operation, probe.resource, probe.arguments)):
                raise HTTPException(409, "The verified write has no current dispatch permit")
            if organization["action_lockdown"]:
                raise HTTPException(423, "Organization action dispatch is locked down")
            if not verified_effect_epoch_current(conn, probe.tenant_id, probe.action_id):
                raise HTTPException(409, "The verified write has no current dispatch authority epoch")
            self._recheck(conn, row)
            if self._next_stage(row["decision_details"]["approval_stages"], self._approvals(conn, row["id"])) is not None:
                raise HTTPException(409, "The approval chain is no longer valid")
            if probe.workflow_job_id is not None and (workflow_guard is None or not workflow_guard(conn)):
                raise HTTPException(409, "The workflow no longer holds a current dispatch lease")
            started = start_dispatch(conn, probe)
            if started is None:
                return reviewable_action(row)
        with tracer.start_as_current_span("syndra.verification.effect.dispatch") as span:
            span.set_attribute("syndra.verification.operation", probe.operation)
            conflict = connector.dispatch(probe)
        return self._observe_prepared_effect(replace(probe, verification_dispatched_at=started), conflict=conflict)

    def _observe_prepared_effect(self, probe: EffectProbe, *, conflict: PreDispatchConflict | None = None) -> dict:
        connector = self._pinned_effect(probe)
        carrier = {"traceparent": probe.traceparent} if probe.traceparent else {}
        with tracer.start_as_current_span("syndra.verification.effect.observe", context=trace_context.extract(carrier)) as span:
            if probe.verification_dispatched_at is None:
                observation = Observation("CANCELLED_BEFORE_EFFECT", {
                    "source": "dispatch.marker", "reason": "dispatch_permit_expired_unused",
                })
            elif conflict is not None:
                observation = Observation("CONFLICT", conflict.evidence)
            elif datetime.now(timezone.utc) >= probe.deadline_at and (connector is None or not connector.observe_at_deadline):
                observation = unknown_observation("verification_deadline_exceeded")
            elif connector is None:
                observation = unknown_observation("pinned_connector_unavailable")
            else:
                observation = connector.observe(probe)
            span.set_attribute("syndra.verification.outcome", observation.outcome)
            terminal = observation.outcome != "UNCERTAIN" or datetime.now(timezone.utc) >= probe.deadline_at
            with self.db.transaction(probe.tenant_id) as conn:
                lock_organization(conn, probe.tenant_id)
                row = action_row(conn, probe.action_id)
                if row["state"] != "DISPATCHED" or not release_probe(conn, probe, terminal=terminal) or not terminal:
                    return reviewable_action(row)
                return self._complete(
                    conn, row, actor_id="verified-effect-observer",
                    reported={"adapter": probe.operation},
                    outcome=observation.outcome, observation={
                        "version": 2, "connector": probe.connector_id, "connector_version": probe.connector_revision,
                        "operation_id": probe.operation_id, "observed_at": datetime.now(timezone.utc).isoformat(),
                        "operator_review_required": observation.outcome in ("UNCERTAIN", "PARTIAL_SUCCESS"),
                        **observation.evidence,
                    },
                )

    def reconcile(self, principal: Principal, action_id: str) -> dict:
        action = self.get(principal, action_id)
        if action["operation"] not in EFFECT_OPERATIONS:
            return self.reconcile_counter(principal, action_id)
        if principal.role != "service_agent":
            principal.require("owner", "admin", "operator", "security_admin")
        if action["state"] == "COMPLETED":
            return action
        if action["state"] != "DISPATCHED":
            raise HTTPException(409, "No dispatched verified action to reconcile")
        with self.db.transaction(principal.tenant_id) as conn:
            validate_current(conn, principal)
            row = action_row(conn, action_id)
            check_agent_scope(conn, principal, agent_row(conn, row["agent_id"]))
            probe = claim_probe(conn, principal.tenant_id, action_id, immediate=True)
        if probe is None:
            raise HTTPException(409, "The action already has an active reconciliation lease")
        return self._observe_prepared_effect(probe)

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
