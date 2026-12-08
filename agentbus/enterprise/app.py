from __future__ import annotations

from contextlib import asynccontextmanager
from time import monotonic
from typing import Annotated

import anyio
import psycopg
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from opentelemetry import metrics, trace
from opentelemetry.trace import SpanKind
from psycopg.types.json import Jsonb
from psycopg_pool import PoolTimeout

from .actions import COUNTER_PREFIX, ActionService, action_row, agent_row, reviewable_action
from .admission import AdmissionBoundary, AdmissionController
from .audit import append_event, digest_json, lock_organization
from .audit_retention import create_retention_router
from .billing import create_billing_router, is_seat_limit_exceeded
from .browser_identity import install_browser_identity
from .auth import (
    Authentication, Principal, new_credential, require_principal, revoke_human_credentials, validate_current,
)
from .config import Settings
from .db import Database
from .effects import load_effect_connectors
from .model_broker import create_model_broker_router, load_model_providers
from .enforcement import create_enforcement_router
from .evidence import load_audit_page
from .observations import load_observers
from .operations import create_operations_router
from .models import (
    ActionInput, AgentInput, AgentPatch, ApprovalInput, CompletionInput, CredentialInput,
    Identifier, MemberRoleInput, MembershipInput, OrganizationPatch, PolicyInput, PolicySimulation, WorkloadBinding,
)
from .policy import load_policy
from .scopes import SCOPED_ROLES, check_agent_scope, create_scope_router, scope_actor, scope_filters
from .stripe_sandbox import create_stripe_sandbox_router, load_stripe_sandbox_destinations
from .telemetry import monitor_event_loop, profile_enabled, record_phase, trace_context
from .registry import agent_public, create_agent, issue_agent_credential, revoke_agent_credential, update_agent

Actor = Annotated[Principal, Depends(require_principal)]
PageSize = Annotated[int, Query(ge=1, le=250)]
Offset = Annotated[int, Query(ge=0, le=10000)]
HUMAN_ROLES = ("owner", "admin", "security_admin", "policy_admin", "developer", "operator", "approver", "auditor", "viewer")
EVIDENCE_ROLES = ("owner", "security_admin", "auditor")
POLICY_ADMIN = ("owner", "admin", "policy_admin")
tracer = trace.get_tracer("syndra.enterprise.http")
meter = metrics.get_meter("syndra.enterprise.http")
request_duration = meter.create_histogram("http.server.request.duration", unit="s")


class RequestBoundary:
    def __init__(self, app, maximum: int = 256 * 1024):
        self.app = app
        self.maximum = maximum

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        arrived = monotonic() if profile_enabled else 0.0
        if scope["method"] in ("POST", "PATCH", "PUT") and not scope["path"].startswith("/v1/mcp/"):
            payload = bytearray()
            with anyio.move_on_after(10) as deadline:
                while True:
                    part = await receive()
                    if part["type"] == "http.disconnect":
                        return
                    content = part.get("body", b"")
                    if len(payload) + len(content) > self.maximum:
                        response = JSONResponse({"detail": "Request body is too large"}, status_code=413)
                        await response(scope, receive, send)
                        return
                    payload.extend(content)
                    if not part.get("more_body", False):
                        break
            if deadline.cancel_called:
                response = JSONResponse({"detail": "Request body deadline exceeded"}, status_code=408)
                await response(scope, receive, send)
                return
            replay_pending = True

            async def replay():
                nonlocal replay_pending
                if replay_pending:
                    replay_pending = False
                    return {"type": "http.request", "body": bytes(payload), "more_body": False}
                return await receive()

            reader = replay
        else:
            reader = receive
        headers = {key.decode("ascii"): value.decode("latin-1") for key, value in scope["headers"] if key == b"traceparent"}
        start = monotonic()
        response_status = 500
        with tracer.start_as_current_span(
            "syndra.enterprise.request", context=trace_context.extract(headers), kind=SpanKind.SERVER,
        ) as span:
            span.set_attribute("http.request.method", scope["method"])
            if profile_enabled:
                record_phase("http.body_and_admission", arrived)

            async def respond(message):
                nonlocal response_status
                if message["type"] == "http.response.start":
                    response_status = message["status"]
                    span.set_attribute("http.response.status_code", response_status)
                    if profile_enabled:
                        record_phase("http.response_headers", arrived)
                    message["headers"] = [
                        *message.get("headers", ()), (b"cache-control", b"no-store"),
                        (b"x-content-type-options", b"nosniff"),
                    ]
                await send(message)

            try:
                await self.app(scope, reader, respond)
            finally:
                route = scope.get("route")
                attributes = {"http.request.method": scope["method"], "http.response.status_code": response_status}
                if route and getattr(route, "path", None):
                    attributes["http.route"] = route.path
                    span.set_attribute("http.route", route.path)
                request_duration.record(monotonic() - start, attributes)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    admission = settings.admission if settings.admission.mode != "off" else None
    db = Database(settings.dsn, control_reserve=min(4, admission.control_limit) if admission else 0)
    auth = Authentication(db, preview=settings.preview, oauth=settings.oauth())
    actions = ActionService(
        db, observers=load_observers(settings.observers, preview=settings.preview),
        effect_connectors=load_effect_connectors(settings.effect_connectors, preview=settings.preview),
    )
    stripe_sandbox = load_stripe_sandbox_destinations(settings.stripe_sandbox_destinations, preview=settings.preview)

    @asynccontextmanager
    async def lifespan(app):
        from .telemetry import configure_telemetry

        configure_telemetry()
        try:
            db.open()
            db.check(allow_quarantine=True)
            async with monitor_event_loop():
                yield
        finally:
            db.close()

    app = FastAPI(title="Syndra Enterprise", version="1.0.0", lifespan=lifespan,
                  docs_url="/docs" if settings.preview else None, redoc_url=None)
    app.state.db = db
    app.state.auth = auth
    app.dependency_overrides[require_principal] = scope_actor
    app.state.actions = actions
    app.state.settings = settings
    app.state.stripe_sandbox_tenants = frozenset(item.tenant for item in stripe_sandbox.values())
    app.add_middleware(RequestBoundary)
    if admission is not None:
        app.add_middleware(AdmissionBoundary, controller=AdmissionController(admission))

    @app.exception_handler(RequestValidationError)
    async def invalid_body(request: Request, error: RequestValidationError):
        # FastAPI's normal response includes arbitrary submitted tool arguments.
        issues = [{"loc": [part for part in issue["loc"]], "type": issue["type"]} for issue in error.errors()[:20]]
        return JSONResponse({"detail": issues}, status_code=422)

    @app.exception_handler(psycopg.Error)
    @app.exception_handler(PoolTimeout)
    async def database_unavailable(request: Request, error: Exception):
        if is_seat_limit_exceeded(error):
            detail = "Plan human seat limit is exhausted"
            if request.url.path.startswith("/scim/v2/"):
                return JSONResponse(
                    {"schemas": ["urn:ietf:params:scim:api:messages:2.0:Error"], "status": "429", "detail": detail},
                    status_code=429, media_type="application/scim+json",
                )
            return JSONResponse({"detail": detail}, status_code=429)
        return JSONResponse({"detail": "Enterprise storage is unavailable or busy"}, status_code=503)

    @app.get("/healthz")
    def health():
        return {"status": "alive"}

    @app.get("/readyz")
    def ready():
        try:
            db.check()
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail="Enterprise storage is unavailable or busy") from exc
        return {"status": "ready"}

    @app.get("/v1/me")
    def me(actor: Actor):
        return actor.public()

    @app.get("/v1/agents")
    def agents(actor: Actor, limit: PageSize = 100, offset: Offset = 0):
        with db.transaction(actor.tenant_id) as conn:
            unrestricted, projects, environments = scope_filters(conn, actor)
            rows = conn.execute(
                """
                SELECT g.* FROM agents g WHERE (%s OR g.id = %s)
                  AND (%s OR EXISTS (
                      SELECT 1 FROM unnest(%s::text[],%s::text[]) AS s(project,environment)
                      WHERE s.project = g.project AND (s.environment IS NULL OR s.environment = g.environment)
                  ))
                  AND principal_resource_permitted(g.tenant_id,%s,g.project,g.environment)
                ORDER BY g.id LIMIT %s OFFSET %s
                """,
                (actor.role != "service_agent", actor.agent_id, unrestricted, projects, environments, actor.id,
                 limit, offset),
            ).fetchall()
            return {"items": [agent_public(row) for row in rows]}

    @app.post("/v1/agents", status_code=201)
    def agent_create(form: AgentInput, actor: Actor):
        return create_agent(db, actor, form)

    @app.get("/v1/agents/{agent_id}")
    def agent_detail(agent_id: Identifier, actor: Actor):
        if actor.role == "service_agent" and actor.agent_id != agent_id:
            raise HTTPException(404, "Agent not found")
        with db.transaction(actor.tenant_id) as conn:
            row = agent_row(conn, agent_id)
            check_agent_scope(conn, actor, row)
            return agent_public(row)

    @app.get("/v1/agents/{agent_id}/revisions")
    def agent_revisions(agent_id: Identifier, actor: Actor, limit: PageSize = 100):
        actor.require(*HUMAN_ROLES)
        with db.transaction(actor.tenant_id) as conn:
            check_agent_scope(conn, actor, agent_row(conn, agent_id))
            return {"items": conn.execute(
                "SELECT revision,snapshot,actor_id,created_at FROM agent_revisions WHERE agent_id = %s ORDER BY revision DESC LIMIT %s",
                (agent_id, limit),
            ).fetchall()}

    @app.patch("/v1/agents/{agent_id}")
    def agent_update(agent_id: Identifier, form: AgentPatch, actor: Actor):
        return update_agent(db, actor, agent_id, form)

    @app.post("/v1/agents/{agent_id}/credentials", status_code=201)
    def agent_credential(agent_id: Identifier, form: CredentialInput, actor: Actor):
        return issue_agent_credential(db, actor, agent_id, form.ttl_seconds)

    @app.delete("/v1/agents/{agent_id}/credentials/{credential_id}", status_code=204)
    def revoke_credential(agent_id: Identifier, credential_id: Identifier, actor: Actor):
        revoke_agent_credential(db, actor, agent_id, credential_id)
        return Response(status_code=204)

    @app.get("/v1/members")
    def members(actor: Actor, limit: PageSize = 100, offset: Offset = 0):
        actor.require("owner", "admin", "security_admin", "auditor")
        with db.transaction(actor.tenant_id) as conn:
            return {"items": conn.execute(
                "SELECT id,role,enabled,created_at FROM principals WHERE role <> 'service_agent' ORDER BY id LIMIT %s OFFSET %s",
                (limit, offset),
            ).fetchall()}

    @app.post("/v1/members", status_code=201)
    def add_member(form: MembershipInput, actor: Actor):
        actor.require("owner")
        if form.role in ("owner", "service_agent") or form.id.startswith("agent."):
            raise HTTPException(422, "Use an assignable human role and member identifier")
        if form.issuer is not None and form.issuer != settings.oidc_issuer:
            raise HTTPException(422, "Membership issuer must match the configured identity provider")
        with db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            row = conn.execute(
                """
                INSERT INTO principals (tenant_id,id,role,issuer,subject) VALUES (%s,%s,%s,%s,%s)
                ON CONFLICT DO NOTHING RETURNING id,role,enabled,created_at
                """,
                (actor.tenant_id, form.id, form.role, form.issuer, form.subject),
            ).fetchone()
            if row is None:
                raise HTTPException(409, "Member or identity binding already exists")
            append_event(conn, actor.tenant_id, actor.id, "identity.member_created", form.id, {"role": form.role})
            return row

    @app.post("/v1/members/{member_id}/preview-credentials", status_code=201)
    def preview_member_credential(member_id: Identifier, form: CredentialInput, actor: Actor):
        if not settings.preview:
            raise HTTPException(404, "Preview credentials are disabled")
        actor.require("owner")
        with db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            row = conn.execute(
                "SELECT 1 FROM principals WHERE id = %s AND enabled AND role <> 'service_agent'", (member_id,),
            ).fetchone()
            if row is None:
                raise HTTPException(404, "Enabled human member not found")
            result = new_credential(conn, actor.tenant_id, member_id, None, form.ttl_seconds)
            append_event(conn, actor.tenant_id, actor.id, "credential.preview_issued", result["id"], {"member_id": member_id})
            return result

    @app.delete("/v1/members/{member_id}", status_code=204)
    def disable_member(member_id: Identifier, actor: Actor):
        actor.require("owner")
        with db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            row = conn.execute(
                "UPDATE principals SET enabled = false WHERE id = %s AND role NOT IN ('owner','service_agent') AND enabled RETURNING id",
                (member_id,),
            ).fetchone()
            if row is None:
                raise HTTPException(404, "Enabled human member not found")
            revoke_human_credentials(conn, member_id)
            append_event(conn, actor.tenant_id, actor.id, "identity.member_disabled", member_id, {})
        return Response(status_code=204)

    @app.patch("/v1/members/{member_id}/role")
    def change_member_role(member_id: Identifier, form: MemberRoleInput, actor: Actor):
        actor.require("owner")
        if form.role in ("owner", "service_agent"):
            raise HTTPException(422, "Select an assignable human role")
        with db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            row = conn.execute(
                """
                UPDATE principals SET role = %s WHERE id = %s AND enabled AND role NOT IN ('owner','service_agent')
                RETURNING id,role,enabled,created_at
                """,
                (form.role, member_id),
            ).fetchone()
            if row is None:
                raise HTTPException(404, "Enabled human member not found")
            if form.role not in SCOPED_ROLES and conn.execute(
                "SELECT 1 FROM principal_resource_scopes WHERE principal_id = %s", (member_id,),
            ).fetchone():
                raise HTTPException(409, "Clear the member's resource scopes before assigning an organization-wide role")
            append_event(conn, actor.tenant_id, actor.id, "identity.member_role_changed", member_id, {"role": form.role})
            return row

    @app.put("/v1/agents/{agent_id}/workload-identity")
    def bind_agent_identity(agent_id: Identifier, form: WorkloadBinding, actor: Actor):
        actor.require("owner", "security_admin")
        if settings.oidc_issuer is None:
            raise HTTPException(409, "An OAuth issuer is required for workload identity")
        with db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            agent_row(conn, agent_id)
            principal_id = f"agent.{agent_id}"
            try:
                with conn.transaction():
                    conn.execute(
                        """
                        INSERT INTO principals (tenant_id,id,role,issuer,subject)
                        VALUES (%s,%s,'service_agent',%s,%s)
                        ON CONFLICT (tenant_id,id) DO UPDATE SET issuer = EXCLUDED.issuer,subject = EXCLUDED.subject
                        """,
                        (actor.tenant_id, principal_id, settings.oidc_issuer, form.subject),
                    )
            except psycopg.errors.UniqueViolation:
                raise HTTPException(409, "Identity is already bound to a principal") from None
            conn.execute(
                "INSERT INTO oidc_workloads (tenant_id,principal_id,agent_id) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                (actor.tenant_id, principal_id, agent_id),
            )
            append_event(conn, actor.tenant_id, actor.id, "identity.workload_bound", principal_id, {"agent_id": agent_id})
            return {"agent_id": agent_id, "principal_id": principal_id, "issuer": settings.oidc_issuer}

    @app.delete("/v1/agents/{agent_id}/workload-identity", status_code=204)
    def unbind_agent_identity(agent_id: Identifier, actor: Actor):
        actor.require("owner", "security_admin")
        with db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            agent_row(conn, agent_id)
            principal_id = f"agent.{agent_id}"
            old = conn.execute("DELETE FROM oidc_workloads WHERE principal_id = %s RETURNING agent_id", (principal_id,)).fetchone()
            if old is None:
                raise HTTPException(404, "Workload identity not found")
            conn.execute("UPDATE principals SET issuer = NULL,subject = NULL WHERE id = %s", (principal_id,))
            append_event(conn, actor.tenant_id, actor.id, "identity.workload_unbound", principal_id, {"agent_id": agent_id})
        return Response(status_code=204)

    @app.get("/v1/policies")
    def policies(actor: Actor, limit: PageSize = 100, offset: Offset = 0):
        actor.require(*HUMAN_ROLES)
        with db.transaction(actor.tenant_id) as conn:
            return {"items": conn.execute(
                "SELECT version,rules,published_at,author_id FROM policy_versions ORDER BY version DESC LIMIT %s OFFSET %s",
                (limit, offset),
            ).fetchall()}

    def publish(actor: Principal, *, form: PolicyInput | None = None, previous: int | None = None) -> dict:
        actor.require(*POLICY_ADMIN)
        with db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            active, _ = load_policy(conn)
            if previous is not None:
                version, rules = load_policy(conn, previous)
                if previous != version:
                    raise HTTPException(404, "Policy version not found")
            else:
                rules = form.rules
            row = conn.execute(
                """
                INSERT INTO policy_versions (tenant_id,version,rules,author_id) VALUES (%s,%s,%s,%s)
                RETURNING version,rules,published_at,author_id
                """,
                (actor.tenant_id, active + 1, Jsonb([rule.model_dump() for rule in rules]), actor.id),
            ).fetchone()
            append_event(conn, actor.tenant_id, actor.id, "policy.published", str(row["version"]), {
                "rules_digest": digest_json(row["rules"]), "previous_version": active, "restored_version": previous,
            })
            return row

    @app.post("/v1/policies", status_code=201)
    def policy_create(form: PolicyInput, actor: Actor):
        return publish(actor, form=form)

    @app.post("/v1/policies/{version}/restore", status_code=201)
    def restore_policy(version: int, actor: Actor):
        if version < 1:
            raise HTTPException(404, "Policy version not found")
        return publish(actor, previous=version)

    @app.post("/v1/policies/simulate")
    def simulate_policy(form: PolicySimulation, actor: Actor):
        actor.require(*POLICY_ADMIN, "security_admin", "auditor")
        with db.transaction(actor.tenant_id) as conn:
            agent = agent_row(conn, form.action.agent_id)
            version, current = load_policy(conn)
            return {
                "current": actions.policy.evaluate(version, current, agent, form.action).public(),
                "proposed": actions.policy.evaluate(0, form.policy.rules, agent, form.action).public(),
            }

    @app.post("/v1/actions/evaluate")
    def evaluate(form: ActionInput, actor: Actor, policy_version: Annotated[int | None, Query(ge=1)] = None):
        return actions.evaluate(actor, form, version=policy_version)

    @app.post("/v1/actions/submit")
    def submit(form: ActionInput, actor: Actor):
        return actions.create(actor, form)

    @app.get("/v1/actions")
    def list_actions(actor: Actor, limit: PageSize = 100, offset: Offset = 0, agent_id: Identifier | None = None):
        with db.transaction(actor.tenant_id) as conn:
            unrestricted, projects, environments = scope_filters(conn, actor)
            rows = conn.execute(
                """
                SELECT a.* FROM actions a JOIN agents g ON (g.tenant_id,g.id) = (a.tenant_id,a.agent_id)
                WHERE (%s OR a.initiator_id = %s) AND (%s::text IS NULL OR a.agent_id = %s)
                  AND (%s OR EXISTS (
                      SELECT 1 FROM unnest(%s::text[],%s::text[]) AS s(project,environment)
                      WHERE s.project = g.project AND (s.environment IS NULL OR s.environment = g.environment)
                  ))
                  AND principal_resource_permitted(g.tenant_id,%s,g.project,g.environment)
                ORDER BY a.created_at DESC,a.id DESC LIMIT %s OFFSET %s
                """,
                (actor.role != "service_agent", actor.id, agent_id, agent_id, unrestricted, projects, environments,
                 actor.id, limit, offset),
            ).fetchall()
            return {"items": [reviewable_action(row) for row in rows]}

    @app.get("/v1/actions/{action_id}")
    def action_detail(action_id: Identifier, actor: Actor):
        return actions.get(actor, action_id)

    @app.post("/v1/actions/{action_id}/approvals")
    def approve(action_id: Identifier, form: ApprovalInput, actor: Actor):
        return actions.approve(actor, action_id, form)

    @app.post("/v1/actions/{action_id}/cancel")
    def cancel_action(action_id: Identifier, actor: Actor):
        return actions.cancel(actor, action_id)

    @app.post("/v1/actions/{action_id}/dispatch")
    def dispatch(action_id: Identifier, actor: Actor):
        return reviewable_action(actions.dispatch(actor, action_id, channel="external"))

    @app.post("/v1/actions/{action_id}/complete")
    def complete(action_id: Identifier, form: CompletionInput, actor: Actor):
        return actions.complete(
            actor.tenant_id, action_id, actor_id=actor.id, reported=form.reported,
            outcome="UNCERTAIN" if form.uncertain else "UNVERIFIABLE", principal=actor,
        )

    @app.post("/v1/actions/{action_id}/execute")
    def execute(action_id: Identifier, actor: Actor):
        actor.require("service_agent")
        return actions.execute(actor, action_id)

    @app.post("/v1/actions/{action_id}/reconcile")
    def reconcile(action_id: Identifier, actor: Actor):
        return actions.reconcile(actor, action_id)

    @app.get("/v1/actions/{action_id}/receipt")
    def receipt(action_id: Identifier, actor: Actor):
        actions.get(actor, action_id)
        with db.transaction(actor.tenant_id) as conn:
            row = action_row(conn, action_id)
            check_agent_scope(conn, actor, agent_row(conn, row["agent_id"]))
            if row["state"] != "COMPLETED":
                raise HTTPException(409, "The action has no outcome receipt")
            fields = ("id", "tenant_id", "agent_id", "fingerprint", "policy_version", "decision", "verification_state",
                      "reported_result", "observation")
            payload = {"version": 1, **{field: row[field] for field in fields}, "finished_at": row["finished_at"].isoformat()}
            return {"receipt": payload, "sha256": digest_json(payload), "integrity": "content-digest-v1"}

    @app.get("/v1/counters/{counter_id}")
    def read_counter(counter_id: Identifier, actor: Actor):
        actor.require("owner", "admin", "operator", "auditor", "security_admin")
        with db.transaction(actor.tenant_id) as conn:
            row = conn.execute(
                "SELECT value,revision,last_action_id FROM verification_counters WHERE resource = %s",
                (f"{COUNTER_PREFIX}{counter_id}",),
            ).fetchone()
            if row is None:
                raise HTTPException(404, "Counter not found")
            return row

    @app.get("/v1/usage")
    def usage(actor: Actor):
        actor.require(*HUMAN_ROLES)
        with db.transaction(actor.tenant_id) as conn:
            return conn.execute(
                """
                SELECT now_month.month, COALESCE(u.actions,0) AS actions, o.monthly_action_limit
                FROM organizations o CROSS JOIN (
                  SELECT date_trunc('month',clock_timestamp() AT TIME ZONE 'UTC')::date AS month
                ) now_month LEFT JOIN monthly_usage u ON (u.tenant_id,u.month) = (o.id,now_month.month)
                WHERE o.id = %s
                """,
                (actor.tenant_id,),
            ).fetchone()

    @app.patch("/v1/usage")
    def change_quota(form: OrganizationPatch, actor: Actor):
        actor.require("owner")
        with db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            conn.execute("UPDATE organizations SET monthly_action_limit = %s WHERE id = %s", (form.monthly_action_limit, actor.tenant_id))
            append_event(conn, actor.tenant_id, actor.id, "organization.quota_changed", actor.tenant_id, form.model_dump())
            return form

    @app.get("/v1/security/alerts")
    def alerts(actor: Actor, limit: PageSize = 100, offset: Offset = 0):
        actor.require("owner", "admin", "security_admin", "operator", "auditor", "viewer")
        with db.transaction(actor.tenant_id) as conn:
            return {"items": conn.execute(
                """
                SELECT id,agent_id,action_id,severity,rule,state,created_at,acknowledged_at
                FROM security_alerts ORDER BY created_at DESC,id DESC LIMIT %s OFFSET %s
                """,
                (limit, offset),
            ).fetchall()}

    @app.post("/v1/security/alerts/{alert_id}/acknowledge")
    def acknowledge(alert_id: Identifier, actor: Actor):
        actor.require("owner", "admin", "security_admin", "operator")
        with db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            row = conn.execute(
                """
                UPDATE security_alerts SET state = 'ACKNOWLEDGED', acknowledged_at = clock_timestamp()
                WHERE id = %s AND state = 'OPEN' RETURNING id,state,acknowledged_at
                """,
                (alert_id,),
            ).fetchone()
            if row is None:
                raise HTTPException(404, "Open alert not found")
            append_event(conn, actor.tenant_id, actor.id, "security.alert.acknowledged", alert_id, {})
            return row

    @app.get("/v1/audit")
    def audit(actor: Actor, limit: PageSize = 100, offset: Offset = 0):
        actor.require("owner", "admin", "security_admin", "auditor")
        with db.transaction(actor.tenant_id) as conn:
            return {"items": conn.execute(
                """
                SELECT sequence,actor_id,kind,target_id,details,created_at,digest,previous_digest
                FROM audit_events ORDER BY sequence DESC LIMIT %s OFFSET %s
                """,
                (limit, offset),
            ).fetchall()}

    @app.get("/v1/audit/export")
    def audit_export(actor: Actor, after: Annotated[int, Query(ge=0, le=2**63 - 1)] = 0, limit: PageSize = 250):
        actor.require(*EVIDENCE_ROLES)
        with db.transaction(actor.tenant_id) as conn:
            organization = lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            if after > organization["audit_sequence"]:
                raise HTTPException(422, "Audit cursor exceeds the current head")
            page = load_audit_page(conn, organization, after, limit)
            append_event(conn, actor.tenant_id, actor.id, "audit.exported", actor.tenant_id,
                         {"after": after, "count": len(page["events"])})
            return page

    app.include_router(create_operations_router())
    app.include_router(create_enforcement_router())
    app.include_router(create_billing_router())
    app.include_router(create_stripe_sandbox_router(stripe_sandbox))
    app.include_router(create_model_broker_router(load_model_providers(settings.model_providers, preview=settings.preview)))
    app.include_router(create_scope_router())
    app.include_router(create_retention_router())

    @app.get("/v1/effect-connectors")
    def effect_connector_inventory(actor: Actor):
        actor.require("owner", "admin", "security_admin", "operator", "auditor")
        return actions.effect_connector_inventory(actor)

    from .siem_delivery import create_siem_router, load_siem_collectors
    app.include_router(create_siem_router(load_siem_collectors(settings.preview)))
    from .workload_credentials import create_workload_credential_router
    app.include_router(create_workload_credential_router())
    if settings.a2a_public_endpoint:
        from .a2a_inbound import create_a2a_router
        app.include_router(create_a2a_router(settings.a2a_public_endpoint, preview=settings.preview))
    install_browser_identity(app, settings, db)
    from .runtime import router as runtime_router
    from .runtime.workflows import router as workflow_router
    app.include_router(runtime_router)
    app.include_router(workflow_router)
    from .scim import create_scim_router
    app.include_router(create_scim_router())
    from .gateway import load_connectors

    connectors = load_connectors(settings.mcp_connectors)
    if not settings.preview and any(connector.allow_development_http for connector in connectors):
        raise ValueError("Development HTTP MCP connectors require enterprise preview mode")

    @app.get("/v1/gateway/connectors")
    def connector_inventory(actor: Actor):
        return {
            "items": [
                {
                    "name": connector.name, "enabled": connector.enabled, "revision": connector.revision,
                    "tools": [{"name": tool.name, "risk": tool.risk, "revision": tool.revision} for tool in connector.tools],
                    "resource_count": len(connector.resources), "prompt_count": len(connector.prompts),
                }
                for connector in connectors if connector.tenant == actor.tenant_id and actor.role != "service_agent"
            ]
        }

    if connectors:
        from .gateway import create_gateway_router
        from .gateway_binding import ControlPlaneGateway

        app.include_router(create_gateway_router(
            ControlPlaneGateway(auth, actions), connectors,
            public_base_url=settings.mcp_public_base_url,
            oauth_issuer=settings.oidc_issuer if settings.mcp_public_base_url else None,
        ))
    return app
