from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import HTTPException

from ..actions import agent_row
from ..audit import append_event, digest_json, lock_organization
from ..auth import Principal, validate_current
from ..authority import live_authority
from ..billing import meter_dispatch
from ..commercial import UTC_MONTH
from ..enforcement import reserve_dispatch_budget
from ..models import ActionInput
from ..policy import DeterministicPolicy, load_policy
from ..telemetry import measure_phase
from .models import (
    DISPATCH_LEASE_SECONDS, LOCAL_DISPATCH_DEADLINE, MAX_OPEN_REQUESTS, RESERVATION_SECONDS,
    BudgetInput, ModelPolicyInput, ReconcileInput, ReserveInput,
)
from .providers import Provider, ProviderBindings, ProviderResult

MODEL_OPERATION = "model.generate"
READ_ROLES = ("owner", "admin", "security_admin", "policy_admin", "auditor")
CONFIGURE_ROLES = ("owner", "admin", "security_admin", "policy_admin")
RECONCILE_ROLES = ("owner", "security_admin")
PRIVATE_FIELDS = frozenset({"tenant_id", "principal_id", "request_digest", "idempotency_key"})
POLICY_FIELDS = "model_id,revision,enabled,max_input_tokens,max_output_tokens,input_nano_usd,output_nano_usd,created_at"


def _effective_state(row: dict, now: datetime) -> str:
    if row["state"] == "dispatched" and row["dispatch_deadline"] <= now:
        return "uncertain"
    if row["state"] == "reserved" and (
        row["expires_at"] <= now or (row["month"].year, row["month"].month) != (now.year, now.month)
    ):
        return "expired"
    return row["state"]


def public_request(row: dict, now: datetime) -> dict:
    result = {k: v for k, v in row.items() if k not in PRIVATE_FIELDS}
    result["state"] = _effective_state(row, now)
    result["reserved_tokens"] = row["input_token_ceiling"] + row["output_token_ceiling"]
    if result["state"] != row["state"]:
        result["outcome_code"] = ("dispatch_outcome_unrecorded" if row["state"] == "dispatched"
                                  else "reservation_expired")
    return result


def _locked_organization(conn, actor: Principal) -> dict:
    org = lock_organization(conn, actor.tenant_id)
    validate_current(conn, actor)
    return org


def _require_workload(actor: Principal) -> str:
    actor.require("service_agent")
    if not actor.agent_id:
        raise HTTPException(403, "A registered workload identity is required")
    return actor.agent_id


def _authorization(conn, org: dict, agent_id: str, model_id: str, key: str) -> tuple[int, dict]:
    if org["action_lockdown"]:
        raise HTTPException(423, "Organization dispatch is locked")
    agent = agent_row(conn, agent_id)
    version, rules = load_policy(conn)
    decision = DeterministicPolicy().evaluate(version, rules, agent, ActionInput(
        agent_id=agent_id, operation=MODEL_OPERATION, resource=f"model:{model_id}", idempotency_key=key,
    ))
    if decision.effect != "ALLOW":
        raise HTTPException(403, "Current workload policy does not authorize this model")
    return version, agent


def _pricing(conn, model_id: str, revision: int | None = None) -> dict | None:
    if revision is None:
        return conn.execute(
            "SELECT * FROM model_policy_versions WHERE model_id = %s ORDER BY revision DESC LIMIT 1",
            (model_id,),
        ).fetchone()
    return conn.execute(
        "SELECT * FROM model_policy_versions WHERE model_id = %s AND revision = %s",
        (model_id, revision),
    ).fetchone()


def _clock(conn) -> datetime:
    return conn.execute("SELECT clock_timestamp() AS now").fetchone()["now"].astimezone(timezone.utc)


def _request(conn, actor: Principal, request_id: str, *, workload_only: bool = False) -> dict:
    if workload_only or actor.role == "service_agent":
        agent_id = _require_workload(actor)
        row = conn.execute(
            "SELECT * FROM model_requests WHERE id = %s AND principal_id = %s AND agent_id = %s",
            (request_id, actor.id, agent_id),
        ).fetchone()
    else:
        actor.require(*READ_ROLES)
        row = conn.execute("SELECT * FROM model_requests WHERE id = %s", (request_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Model request not found")
    return row


def _request_digest(model_id: str, prompt: str, output_ceiling: int) -> str:
    return digest_json({"model_id": model_id, "prompt": prompt, "max_output_tokens": output_ceiling})


def _release(conn, month, held_tokens: int, held_nano_usd: int, *, used_tokens: int = 0,
             used_nano_usd: int = 0) -> None:
    conn.execute(
        """
        UPDATE model_budget_usage SET held_tokens = held_tokens - %s, held_nano_usd = held_nano_usd - %s,
            used_tokens = used_tokens + %s, used_nano_usd = used_nano_usd + %s
        WHERE month = %s
        """,
        (held_tokens, held_nano_usd, used_tokens, used_nano_usd, month),
    )


def _expire_reservations(conn, tenant_id: str, audit_actor: str) -> None:
    expired = conn.execute(
        f"""
        UPDATE model_requests SET state = 'expired', outcome_code = 'reservation_expired',
            updated_at = clock_timestamp()
        WHERE state = 'reserved' AND (expires_at <= clock_timestamp() OR month <> {UTC_MONTH})
        RETURNING id,month,input_token_ceiling,output_token_ceiling,reserved_nano_usd
        """,
    ).fetchall()
    if not expired:
        return
    by_month = defaultdict(lambda: [0, 0])
    for row in expired:
        amounts = by_month[row["month"]]
        amounts[0] += row["input_token_ceiling"] + row["output_token_ceiling"]
        amounts[1] += row["reserved_nano_usd"]
    for month, (tokens, nano_usd) in by_month.items():
        _release(conn, month, tokens, nano_usd)
    append_event(conn, tenant_id, audit_actor, "model.reservations.expired", tenant_id,
                 {"requests": sorted(row["id"] for row in expired)})


def _mark_overdue(conn, row: dict, actor: Principal) -> dict:
    result = conn.execute(
        """
        UPDATE model_requests SET state = 'uncertain', outcome_code = 'dispatch_outcome_unrecorded',
            updated_at = clock_timestamp()
        WHERE id = %s RETURNING *
        """, (row["id"],),
    ).fetchone()
    append_event(conn, actor.tenant_id, actor.id, "model.request.uncertain", row["id"],
                 {"outcome_code": result["outcome_code"]})
    return result


class ModelBroker:
    def __init__(self, db, providers: ProviderBindings):
        self.db = db
        self.providers = providers

    def provider(self, tenant_id: str, model_id: str) -> Provider:
        profile = self.providers.get((tenant_id, model_id))
        if not profile:
            raise HTTPException(404, "Model binding not found")
        return profile

    def write_policy(self, actor: Principal, model_id: str, form: ModelPolicyInput) -> dict:
        actor.require(*CONFIGURE_ROLES)
        provider = self.provider(actor.tenant_id, model_id)
        with self.db.transaction(actor.tenant_id) as conn:
            _locked_organization(conn, actor)
            current = _pricing(conn, model_id)
            revision = current["revision"] if current else 0
            if revision != form.expected_revision:
                raise HTTPException(409, "Model policy revision has changed")
            row = conn.execute(
                f"""
                INSERT INTO model_policy_versions (tenant_id,model_id,revision,enabled,binding_digest,
                    max_input_tokens,max_output_tokens,input_nano_usd,output_nano_usd)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING {POLICY_FIELDS}
                """,
                (actor.tenant_id, model_id, revision + 1, form.enabled, provider.binding_digest,
                 form.max_input_tokens, form.max_output_tokens, form.input_nano_usd, form.output_nano_usd),
            ).fetchone()
            append_event(conn, actor.tenant_id, actor.id, "model.policy.published", model_id,
                         {**form.model_dump(exclude={"expected_revision"}), "revision": revision + 1,
                          "provider": provider.kind, "binding_digest": provider.binding_digest})
            return row

    def budget(self, actor: Principal, form: BudgetInput | None = None) -> dict:
        actor.require(*(CONFIGURE_ROLES if form is not None else READ_ROLES))
        with self.db.transaction(actor.tenant_id) as conn:
            _locked_organization(conn, actor)
            _expire_reservations(conn, actor.tenant_id, actor.id)
            budget = conn.execute(
                "SELECT revision,monthly_tokens,monthly_nano_usd FROM model_budgets",
            ).fetchone()
            if form is not None:
                revision = budget["revision"] if budget else 0
                if revision != form.expected_revision:
                    raise HTTPException(409, "Model budget revision has changed")
                budget = conn.execute(
                    """
                    INSERT INTO model_budgets (tenant_id,revision,monthly_tokens,monthly_nano_usd)
                    VALUES (%s,%s,%s,%s) ON CONFLICT (tenant_id) DO UPDATE
                    SET revision = EXCLUDED.revision, monthly_tokens = EXCLUDED.monthly_tokens,
                        monthly_nano_usd = EXCLUDED.monthly_nano_usd
                    RETURNING revision,monthly_tokens,monthly_nano_usd
                    """,
                    (actor.tenant_id, revision + 1, form.monthly_tokens, form.monthly_nano_usd),
                ).fetchone()
                append_event(conn, actor.tenant_id, actor.id, "model.budget.updated", actor.tenant_id, budget)
            usage = conn.execute(
                f"""
                SELECT month,held_tokens,held_nano_usd,used_tokens,used_nano_usd
                FROM model_budget_usage WHERE month = {UTC_MONTH}
                """,
            ).fetchone()
            return {"budget": budget, "usage": usage}

    def catalog(self, actor: Principal) -> dict:
        actor.require(*READ_ROLES)
        bindings = {label: provider for (tenant, label), provider in self.providers.items() if tenant == actor.tenant_id}
        with self.db.transaction(actor.tenant_id) as conn:
            validate_current(conn, actor)
            if not bindings:
                return {"items": []}
            policies = conn.execute(
                f"""
                SELECT DISTINCT ON (model_id) {POLICY_FIELDS},binding_digest,
                    EXISTS (SELECT 1 FROM model_requests r
                        WHERE (r.tenant_id,r.model_id,r.price_revision) = (p.tenant_id,p.model_id,p.revision)
                          AND r.outcome_code = 'provider_limits_exceeded') AS limited
                FROM model_policy_versions p WHERE model_id = ANY(%s) ORDER BY model_id,revision DESC
                """,
                (list(bindings),),
            ).fetchall()
            active = {policy["model_id"]: policy for policy in policies}
            latest = conn.execute(
                """
                SELECT model.id AS model_id,result.outcome_code,result.provider_status,result.updated_at
                FROM unnest(%s::text[]) AS model(id)
                CROSS JOIN LATERAL (
                    SELECT outcome_code,provider_status,updated_at FROM model_requests
                    WHERE model_id = model.id AND outcome_code IS NOT NULL AND state IN ('uncertain','settled')
                    ORDER BY created_at DESC,id DESC LIMIT 1
                ) AS result
                """,
                (list(bindings),),
            ).fetchall()
            latest_by_model = {outcome.pop("model_id"): outcome for outcome in latest}
            items = []
            for label, provider in sorted(bindings.items()):
                policy = active.get(label)
                enabled = False
                if policy:
                    matches = policy.pop("binding_digest") == provider.binding_digest
                    limited = policy.pop("limited")
                    enabled = matches and policy["enabled"] and not limited
                items.append({
                    "model_id": label, "provider": provider.kind, "policy": policy,
                    "enabled": enabled, "last_outcome": latest_by_model.get(label),
                })
            return {"items": items}

    def reserve(self, actor: Principal, form: ReserveInput) -> dict:
        agent_id = _require_workload(actor)
        request_digest = _request_digest(form.model_id, form.prompt, form.max_output_tokens)
        with self.db.transaction(actor.tenant_id) as conn:
            organization = live_authority(conn, actor, shared=True)
            with measure_phase("db.model_budget_lock"):
                budget = conn.execute(
                    """
                    SELECT monthly_tokens, monthly_nano_usd FROM model_budgets
                    WHERE tenant_id = %s FOR UPDATE
                    """,
                    (actor.tenant_id,),
                ).fetchone()
            _expire_reservations(conn, actor.tenant_id, actor.id)
            prior = conn.execute(
                """
                SELECT * FROM model_requests WHERE principal_id = %s AND agent_id = %s AND idempotency_key = %s
                """,
                (actor.id, agent_id, form.idempotency_key),
            ).fetchone()
            if prior:
                if prior["request_digest"] != request_digest:
                    raise HTTPException(409, "Model idempotency key has already been used with different input")
                return public_request(prior, _clock(conn))
            provider = self.provider(actor.tenant_id, form.model_id)
            _, agent = _authorization(conn, organization, agent_id, form.model_id, form.idempotency_key)
            price = self._eligible_price(conn, form.model_id, provider)
            if len(form.prompt.encode("utf-8")) + 64 > price["max_input_tokens"]:
                raise HTTPException(422, "Prompt exceeds the configured conservative input estimate")
            if form.max_output_tokens > price["max_output_tokens"]:
                raise HTTPException(422, "Requested output limit exceeds the configured model policy")
            active = conn.execute(
                """
                SELECT count(*) AS total FROM model_requests
                WHERE state = 'reserved' OR (state = 'dispatched' AND dispatch_deadline > clock_timestamp())
                """,
            ).fetchone()["total"]
            if active >= MAX_OPEN_REQUESTS:
                raise HTTPException(429, "Organization model request concurrency limit is exhausted")
            if budget is None:
                raise HTTPException(409, "Configure an organization model budget before reserving")
            reserved_tokens = price["max_input_tokens"] + form.max_output_tokens
            reserved_nano = price["max_input_tokens"] * price["input_nano_usd"] + form.max_output_tokens * price["output_nano_usd"]
            if reserved_tokens > budget["monthly_tokens"] or reserved_nano > budget["monthly_nano_usd"]:
                raise HTTPException(429, "Organization model budget is exhausted")
            period = conn.execute(
                f"""
                INSERT INTO model_budget_usage (tenant_id,month,held_tokens,held_nano_usd)
                VALUES (%s,{UTC_MONTH},%s,%s)
                ON CONFLICT (tenant_id,month) DO UPDATE
                SET held_tokens = model_budget_usage.held_tokens + EXCLUDED.held_tokens,
                    held_nano_usd = model_budget_usage.held_nano_usd + EXCLUDED.held_nano_usd
                WHERE model_budget_usage.used_tokens + model_budget_usage.held_tokens + EXCLUDED.held_tokens <= %s
                  AND model_budget_usage.used_nano_usd + model_budget_usage.held_nano_usd + EXCLUDED.held_nano_usd <= %s
                RETURNING month
                """,
                (actor.tenant_id, reserved_tokens, reserved_nano, budget["monthly_tokens"], budget["monthly_nano_usd"]),
            ).fetchone()
            if period is None:
                raise HTTPException(429, "Organization model budget is exhausted")
            row = conn.execute(
                """
                INSERT INTO model_requests (tenant_id,id,agent_id,principal_id,project,environment,model_id,
                    provider,price_revision,request_digest,idempotency_key,month,input_token_ceiling,
                    output_token_ceiling,reserved_nano_usd,state,expires_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'reserved',
                        clock_timestamp() + make_interval(secs => %s))
                RETURNING *
                """,
                (actor.tenant_id, uuid4().hex, agent_id, actor.id, agent["project"], agent["environment"], form.model_id,
                 provider.kind, price["revision"], request_digest, form.idempotency_key, period["month"],
                 price["max_input_tokens"], form.max_output_tokens, reserved_nano, RESERVATION_SECONDS),
            ).fetchone()
            append_event(conn, actor.tenant_id, actor.id, "model.request.reserved", row["id"], {
                "agent_id": agent_id, "model_id": row["model_id"], "price_revision": price["revision"],
                "reserved_tokens": reserved_tokens, "reserved_nano_usd": reserved_nano,
            })
            return public_request(row, _clock(conn))

    @staticmethod
    def _eligible_price(conn, model_id: str, provider: Provider) -> dict:
        row = _pricing(conn, model_id)
        if not row or not row["enabled"] or row["binding_digest"] != provider.binding_digest:
            raise HTTPException(403, "No active model policy matches this provider binding")
        if conn.execute(
            """
            SELECT 1 FROM model_requests WHERE model_id = %s AND price_revision = %s
                AND outcome_code = 'provider_limits_exceeded' LIMIT 1
            """, (model_id, row["revision"]),
        ).fetchone():
            raise HTTPException(423, "Model policy revision is locked after a provider limit violation")
        return row

    def begin(self, actor: Principal, request_id: str, prompt: str) -> tuple[dict, Provider | None]:
        with self.db.transaction(actor.tenant_id) as conn:
            organization = lock_organization(conn, actor.tenant_id)
            return self.begin_locked(conn, organization, actor, request_id, prompt)

    def begin_locked(
        self, conn, organization: dict, actor: Principal, request_id: str, prompt: str, *,
        workflow_job_id: str | None = None,
    ) -> tuple[dict, Provider | None]:
        agent_id = _require_workload(actor)
        validate_current(conn, actor)
        _expire_reservations(conn, actor.tenant_id, actor.id)
        row = _request(conn, actor, request_id, workload_only=True)
        if _request_digest(row["model_id"], prompt, row["output_token_ceiling"]) != row["request_digest"]:
            raise HTTPException(409, "Prompt differs from the reserved model request")
        if row["state"] != "reserved":
            return public_request(row, _clock(conn)), None

        binding = conn.execute("SELECT job_id FROM runtime_model_requests WHERE request_id = %s", (request_id,)).fetchone()
        if (binding["job_id"] if binding else None) != workflow_job_id:
            raise HTTPException(409, "Model reservation belongs to a workflow step")
        provider = self.provider(actor.tenant_id, row["model_id"])
        active_price = self._eligible_price(conn, row["model_id"], provider)
        if active_price["revision"] != row["price_revision"]:
            raise HTTPException(409, "Model policy changed after reservation")
        version, agent = _authorization(conn, organization, agent_id, row["model_id"], row["idempotency_key"])
        if (agent["project"], agent["environment"]) != (row["project"], row["environment"]):
            raise HTTPException(409, "Workload scope changed after reservation")
        within_budget = conn.execute(
            """
            SELECT 1 FROM model_budgets b JOIN model_budget_usage u ON u.tenant_id = b.tenant_id
            WHERE u.month = %s AND u.used_tokens + u.held_tokens <= b.monthly_tokens
              AND u.used_nano_usd + u.held_nano_usd <= b.monthly_nano_usd
            """, (row["month"],),
        ).fetchone()
        if within_budget is None:
            raise HTTPException(429, "Organization model budget is exhausted")
        granted = conn.execute(
            f"""
            UPDATE model_requests SET state = 'dispatched', dispatch_policy_version = %s,
                dispatch_deadline = clock_timestamp() + make_interval(secs => %s),
                updated_at = clock_timestamp()
            WHERE id = %s AND state = 'reserved' AND expires_at > clock_timestamp() AND month = {UTC_MONTH}
            RETURNING *
            """, (version, DISPATCH_LEASE_SECONDS, request_id),
        ).fetchone()
        if granted is None:
            return public_request(row, _clock(conn)), None
        reserve_dispatch_budget(conn, agent, MODEL_OPERATION)
        meter_dispatch(conn, actor.tenant_id)
        append_event(conn, actor.tenant_id, actor.id, "model.request.dispatched", request_id,
                     {"policy_version": version, "price_revision": row["price_revision"]})
        return public_request(granted, _clock(conn)), provider

    def cancellation_requested(self, tenant_id: str, request_id: str) -> bool:
        with self.db.transaction(tenant_id) as conn:
            return conn.execute(
                "SELECT cancel_requested FROM model_requests WHERE id = %s", (request_id,),
            ).fetchone()["cancel_requested"]

    def finish(self, actor: Principal, request_id: str, result: ProviderResult) -> tuple[dict, bool]:
        with self.db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            return self.finish_locked(conn, actor, request_id, result)

    def finish_locked(self, conn, actor: Principal, request_id: str, result: ProviderResult) -> tuple[dict, bool]:
        # An already authorized result retains its accounting obligation after live authority changes.
        row = _request(conn, actor, request_id, workload_only=True)
        if row["state"] not in ("dispatched", "uncertain"):
            return public_request(row, _clock(conn)), False
        if result.outcome_code == LOCAL_DISPATCH_DEADLINE:
            # The local deadline guard runs before the provider task is created.
            if row["state"] == "uncertain" and row["outcome_code"] != "dispatch_outcome_unrecorded":
                return public_request(row, _clock(conn)), False
            _release(conn, row["month"], row["input_token_ceiling"] + row["output_token_ceiling"], row["reserved_nano_usd"])
            final = conn.execute(
                """
                UPDATE model_requests SET state = 'expired', outcome_code = %s,
                    dispatch_deadline = NULL, dispatch_policy_version = NULL, updated_at = clock_timestamp()
                WHERE id = %s RETURNING *
                """,
                (LOCAL_DISPATCH_DEADLINE, request_id),
            ).fetchone()
            append_event(conn, actor.tenant_id, actor.id, "model.request.expired", request_id,
                         {"outcome_code": LOCAL_DISPATCH_DEADLINE})
            return public_request(final, _clock(conn)), False
        if result.input_tokens is None or result.output_tokens is None:
            final = conn.execute(
                """
                UPDATE model_requests SET state = 'uncertain', outcome_code = %s,
                    provider_status = %s, updated_at = clock_timestamp()
                WHERE id = %s RETURNING *
                """,
                (result.outcome_code, result.status, request_id),
            ).fetchone()
            append_event(conn, actor.tenant_id, actor.id, "model.request.uncertain", request_id,
                         {"outcome_code": result.outcome_code, "provider_status": result.status})
            return public_request(final, _clock(conn)), False
        final = self._settle(conn, actor, row, result.input_tokens, result.output_tokens,
                             result.outcome_code, provider_status=result.status, output=result.text)
        try:
            validate_current(conn, actor)
        except HTTPException:
            return public_request(final, _clock(conn)), False
        disclose = not final["cancel_requested"] and final["outcome_code"] == "provider_reported"
        return public_request(final, _clock(conn)), disclose

    @staticmethod
    def _settle(conn, actor: Principal, row: dict, input_tokens: int, output_tokens: int, outcome: str, *,
                output: str | None = None, provider_status: int | None = None, evidence: str | None = None) -> dict:
        price = _pricing(conn, row["model_id"], row["price_revision"])
        actual = input_tokens * price["input_nano_usd"] + output_tokens * price["output_nano_usd"]
        if (input_tokens > row["input_token_ceiling"] or output_tokens > row["output_token_ceiling"]):
            outcome = "provider_limits_exceeded"
        usage_source = "operator_attested" if evidence else "provider_reported"
        digest = digest_json(output) if output is not None else None
        _release(conn, row["month"], row["input_token_ceiling"] + row["output_token_ceiling"], row["reserved_nano_usd"],
                 used_tokens=input_tokens + output_tokens, used_nano_usd=actual)
        settled = conn.execute(
            """
            UPDATE model_requests SET state = 'settled', input_tokens = %s, output_tokens = %s,
                actual_nano_usd = %s, usage_source = %s, output_digest = %s,
                provider_status = COALESCE(%s,provider_status), outcome_code = %s,
                evidence_digest = %s, updated_at = clock_timestamp()
            WHERE id = %s RETURNING *
            """,
            (input_tokens, output_tokens, actual, usage_source, digest, provider_status, outcome, evidence, row["id"]),
        ).fetchone()
        append_event(conn, actor.tenant_id, actor.id, "model.request.settled", row["id"], {
            "input_tokens": input_tokens, "output_tokens": output_tokens, "actual_nano_usd": actual,
            "price_revision": row["price_revision"], "usage_source": usage_source, "evidence_digest": evidence,
            "outcome_code": outcome, "output_digest": digest,
        })
        return settled

    def cancel(self, actor: Principal, request_id: str) -> dict:
        if actor.role != "service_agent":
            actor.require(*RECONCILE_ROLES)
        with self.db.transaction(actor.tenant_id) as conn:
            _locked_organization(conn, actor)
            _expire_reservations(conn, actor.tenant_id, actor.id)
            row = _request(conn, actor, request_id)
            if row["state"] == "dispatched" and _effective_state(row, _clock(conn)) == "uncertain":
                row = _mark_overdue(conn, row, actor)
            if row["state"] not in ("reserved", "dispatched") or row["cancel_requested"]:
                return public_request(row, _clock(conn))
            if row["state"] == "reserved":
                _release(conn, row["month"], row["input_token_ceiling"] + row["output_token_ceiling"], row["reserved_nano_usd"])
                row = conn.execute(
                    """
                    UPDATE model_requests SET state = 'cancelled', cancel_requested = true,
                        outcome_code = 'cancelled_before_dispatch', updated_at = clock_timestamp()
                    WHERE id = %s RETURNING *
                    """, (request_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    UPDATE model_requests SET cancel_requested = true, updated_at = clock_timestamp()
                    WHERE id = %s RETURNING *
                    """, (request_id,),
                ).fetchone()
            append_event(conn, actor.tenant_id, actor.id, "model.request.cancel_requested", request_id,
                         {"state": row["state"]})
            return public_request(row, _clock(conn))

    def reconcile(self, actor: Principal, request_id: str, form: ReconcileInput) -> dict:
        actor.require(*RECONCILE_ROLES)
        with self.db.transaction(actor.tenant_id) as conn:
            _locked_organization(conn, actor)
            row = _request(conn, actor, request_id)
            if _effective_state(row, _clock(conn)) != "uncertain":
                raise HTTPException(409, "Only an uncertain model dispatch can be reconciled")
            settled = self._settle(conn, actor, row, form.input_tokens, form.output_tokens,
                                   f"operator_{form.outcome}", evidence=digest_json(form.evidence_reference))
            return public_request(settled, _clock(conn))

    def inspect(self, actor: Principal, request_id: str) -> dict:
        with self.db.transaction(actor.tenant_id) as conn:
            validate_current(conn, actor)
            return public_request(_request(conn, actor, request_id), _clock(conn))

    def list_requests(self, actor: Principal, state: str | None, limit: int, offset: int) -> dict:
        if actor.role != "service_agent":
            actor.require(*READ_ROLES)
        with self.db.transaction(actor.tenant_id) as conn:
            validate_current(conn, actor)
            now = _clock(conn)
            if actor.role == "service_agent":
                predicate = "WHERE principal_id = %s AND agent_id = %s"
                params = [actor.id, _require_workload(actor)]
            else:
                predicate = "WHERE true"
                params = []
            rows = conn.execute(
                f"""
                SELECT * FROM model_requests {predicate}
                AND (%s::text IS NULL OR CASE
                        WHEN state = 'dispatched' AND dispatch_deadline <= %s THEN 'uncertain'
                        WHEN state = 'reserved' AND (expires_at <= %s OR month <> {UTC_MONTH}) THEN 'expired'
                        ELSE state END = %s)
                ORDER BY created_at DESC,id DESC LIMIT %s OFFSET %s
                """,
                (*params, state, now, now, state, limit, offset),
            ).fetchall()
            return {"items": [public_request(row, now) for row in rows]}
