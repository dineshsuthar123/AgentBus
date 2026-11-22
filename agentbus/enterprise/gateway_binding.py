from .actions import ActionService
from .auth import Authentication
from .gateway import GatewayAction, GatewayIdentity
from .models import ActionInput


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
