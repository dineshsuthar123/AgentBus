from fastapi import HTTPException

from .actions import ActionService, agent_row
from .audit import append_event, digest_json, lock_organization
from .auth import Authentication
from .billing import meter_dispatch
from .enforcement import reserve_dispatch_budget
from .gateway import GatewayAction, GatewayIdentity
from .gateway.subscriptions import METHOD as SUBSCRIPTION_METHOD, SubscriptionTarget
from .models import ActionInput
from .policy import load_policy
from .scopes import check_agent_scope


class ControlPlaneGateway:
    def __init__(self, authentication: Authentication, actions: ActionService):
        self.authentication = authentication
        self.actions = actions

    def authorize(self, bearer: str, resource: str | None = None) -> GatewayIdentity:
        principal = self.authentication.identify(bearer, audience=resource)
        principal.require("service_agent")
        return GatewayIdentity(principal.tenant_id, principal.agent_id)

    def consume_request_budget(self, tenant: str, connector: str, limit: int) -> int:
        with self.actions.db.transaction(tenant) as connection:
            row = connection.execute(
                "SELECT account_gateway_request(%s, %s, %s) AS retry_after",
                (tenant, connector, limit),
            ).fetchone()
        return row["retry_after"]

    def evaluate(self, bearer: str, action: GatewayAction, resource: str | None = None) -> dict:
        principal = self.authentication.identify(bearer, audience=resource)
        return self.actions.evaluate(principal, ActionInput.model_validate(action.as_dict()))

    def submit(self, bearer: str, action: GatewayAction, resource: str | None = None) -> dict:
        principal = self.authentication.identify(bearer, audience=resource)
        event = self.actions.create(principal, ActionInput.model_validate(action.as_dict()))
        return {**event, "status": event["state"]}

    def dispatch(self, bearer: str, action_id: str, resource: str | None = None) -> bool:
        principal = self.authentication.identify(bearer, audience=resource)
        self.actions.dispatch(principal, action_id, channel="mcp")
        return True

    def complete(self, tenant: str, action_id: str, reported: dict, uncertain: bool) -> None:
        self.actions.complete(
            tenant, action_id, actor_id="mcp-gateway", reported=dict(reported),
            outcome="UNCERTAIN" if uncertain else "UNVERIFIABLE",
        )

    def subscription_access(
        self, bearer: str, resource: str | None, identity: GatewayIdentity, target: SubscriptionTarget, opening: bool,
    ) -> tuple[str, ...]:
        principal = self.authentication.identify(bearer, audience=resource)
        principal.require("service_agent")
        if GatewayIdentity(principal.tenant_id, principal.agent_id) != identity:
            raise HTTPException(403, "MCP subscription identity changed")
        tenant = identity.tenant
        with self.actions.db.transaction(tenant) as conn:
            organization = (
                lock_organization(conn, tenant) if opening else conn.execute(
                    "SELECT action_lockdown FROM organizations WHERE id = %s", (tenant,),
                ).fetchone()
            )
            agent = agent_row(conn, identity.agent_id)
            check_agent_scope(conn, principal, agent)
            if organization is None or organization["action_lockdown"]:
                raise HTTPException(423, "MCP subscriptions are locked down")
            version, rules = load_policy(conn)
            permitted = []
            for uri in target.uris:
                action = ActionInput(
                    agent_id=identity.agent_id, operation=SUBSCRIPTION_METHOD, resource=f"mcp:{target.connector}:{uri}",
                    arguments={"input": {}, "connector_revision": target.revision}, idempotency_key="subscription-check",
                )
                if all(
                    self.actions.policy.evaluate(version, rules, agent, action.model_copy(update={"operation": method})).effect
                    == "ALLOW"
                    for method in (SUBSCRIPTION_METHOD, "resources/read")
                ):
                    permitted.append(uri)
            if permitted and opening:
                reserve_dispatch_budget(conn, agent, SUBSCRIPTION_METHOD)
                meter_dispatch(conn, tenant)
                append_event(conn, tenant, principal.id, "mcp.subscription.dispatch_permitted", target.connector, {
                    "policy_version": version, "resource_count": len(permitted), "resource_scope_digest": digest_json(permitted),
                })
            return tuple(permitted)
