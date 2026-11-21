from dataclasses import asdict, dataclass
from typing import Protocol

from .models import ActionInput, Rule


@dataclass(frozen=True)
class Decision:
    effect: str
    policy_version: int
    matched: tuple[str, ...]
    approval_stages: tuple[dict, ...]
    require_verification: bool
    reason: str

    def public(self) -> dict:
        return {**asdict(self), "decision": self.effect}


class PolicyProvider(Protocol):
    def evaluate(self, version: int, rules: list[Rule], agent: dict, action: ActionInput) -> Decision: ...


class DeterministicPolicy:
    def evaluate(self, version: int, rules: list[Rule], agent: dict, action: ActionInput) -> Decision:
        if not agent["enabled"] or action.operation not in agent["capabilities"]:
            return Decision("DENY", version, (), (), False, "Agent lacks the registered capability")
        matches = [
            rule for rule in rules
            if (
                rule.operation == action.operation
                and (rule.resource is None or action.resource == rule.resource)
                and (rule.resource_prefix is None or action.resource.startswith(rule.resource_prefix))
                and (rule.project is None or agent["project"] == rule.project)
                and (rule.environment is None or agent["environment"] == rule.environment)
                and (rule.agent_id is None or agent["id"] == rule.agent_id)
            )
        ]
        names = tuple(rule.name for rule in matches)
        effects = {rule.effect for rule in matches}
        verify = "REQUIRE_ADDITIONAL_VERIFICATION" in effects
        approvals = tuple(rule.approval_stages for rule in matches if rule.effect == "REQUIRE_APPROVAL")
        if not matches or "DENY" in effects:
            return Decision("DENY", version, names, (), False, "Explicit deny or default deny")
        if "DEFER" in effects:
            return Decision("DEFER", version, names, (), verify, "Evaluation deferred by an applicable rule")
        if approvals and any(chain != approvals[0] for chain in approvals):
            return Decision("DEFER", version, names, (), verify, "Applicable approval chains conflict")
        if approvals:
            stages = tuple(stage.model_dump() for stage in approvals[0])
            return Decision("REQUIRE_APPROVAL", version, names, stages, verify, "Approval stages are required")
        if verify:
            return Decision("REQUIRE_ADDITIONAL_VERIFICATION", version, names, (), True, "An independent observer is required")
        return Decision("ALLOW", version, names, (), False, "An applicable policy allows the action")


def load_policy(conn, version: int | None = None) -> tuple[int, list[Rule]]:
    if version is None:
        row = conn.execute("SELECT version,rules FROM policy_versions ORDER BY version DESC LIMIT 1").fetchone()
    else:
        row = conn.execute("SELECT version,rules FROM policy_versions WHERE version = %s", (version,)).fetchone()
    if row is None:
        return 0, []
    return row["version"], [Rule.model_validate(rule) for rule in row["rules"]]
