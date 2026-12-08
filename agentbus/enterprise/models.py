from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from .audit import digest_json
from .auth import IDENTIFIER_PATTERN

Identifier = Annotated[str, StringConstraints(pattern=f"^{IDENTIFIER_PATTERN}$")]
Label = Annotated[str, StringConstraints(min_length=1, max_length=160, strip_whitespace=True)]
Operation = Annotated[str, StringConstraints(min_length=1, max_length=160, pattern=r"^[a-zA-Z0-9_.:/-]+$")]
Resource = Annotated[str, StringConstraints(min_length=1, max_length=500, pattern=r"^[^\x00-\x1f\x7f]+$")]
Role = Literal["owner", "admin", "security_admin", "policy_admin", "developer", "operator", "approver", "auditor", "viewer", "service_agent"]
Outcome = Literal["VERIFIED_SUCCESS", "VERIFIED_FAILURE", "PARTIAL_SUCCESS", "CONFLICT", "UNCERTAIN", "UNVERIFIABLE", "CANCELLED_BEFORE_EFFECT"]
Effect = Literal["ALLOW", "DENY", "REQUIRE_APPROVAL", "REQUIRE_ADDITIONAL_VERIFICATION", "DEFER"]
ApprovalRole = Literal["owner", "admin", "security_admin", "policy_admin", "operator", "approver"]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AgentInput(Input):
    name: Label
    project: Identifier = "default"
    environment: Identifier = "development"
    framework: Label = "custom"
    provider: Label = "unspecified"
    owner_id: Identifier | None = None
    capabilities: list[Operation] = Field(default_factory=list, max_length=100)
    version: Label = "1"


class AgentPatch(Input):
    name: Label | None = None
    owner_id: Identifier | None = None
    version: Label | None = None
    capabilities: list[Operation] | None = Field(default=None, max_length=100)
    enabled: bool | None = None


class MembershipInput(Input):
    id: Identifier
    role: Role
    issuer: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None = None
    subject: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None = None

    @model_validator(mode="after")
    def complete_identity(self):
        if (self.issuer is None) != (self.subject is None):
            raise ValueError("Provide issuer and subject together")
        return self


class CredentialInput(Input):
    ttl_seconds: int = Field(default=3600, ge=60, le=3600)


class ActionInput(Input):
    agent_id: Identifier
    operation: Annotated[str, StringConstraints(min_length=1, max_length=160, pattern=r"^[a-zA-Z0-9_.:/-]+$")]
    resource: Resource
    arguments: dict[str, Any] = Field(default_factory=dict, max_length=100)
    idempotency_key: Identifier

    @field_validator("arguments")
    @classmethod
    def validate_arguments(cls, arguments: dict) -> dict:
        try:
            digest_json(arguments)
        except (ValueError, TypeError, RecursionError):
            raise ValueError("Arguments must contain finite, serializable JSON") from None
        return arguments


class ApprovalStage(Input):
    role: ApprovalRole
    count: int = Field(default=1, ge=1, le=5)


class Rule(Input):
    name: Label
    effect: Effect
    operation: Operation
    resource: Resource | None = None
    resource_prefix: Resource | None = None
    project: Identifier | None = None
    environment: Identifier | None = None
    agent_id: Identifier | None = None
    approval_stages: list[ApprovalStage] = Field(default_factory=list, max_length=5)

    @model_validator(mode="after")
    def coherent_approval(self):
        if (self.effect == "REQUIRE_APPROVAL") != bool(self.approval_stages):
            raise ValueError("Approval effects require explicit stages")
        return self


class PolicyInput(Input):
    rules: list[Rule] = Field(max_length=200)

    @model_validator(mode="after")
    def unique_names(self):
        if len({rule.name for rule in self.rules}) != len(self.rules):
            raise ValueError("Rule names must be unique")
        return self


class ApprovalInput(Input):
    decision: Literal["approve", "reject"]
    reason: Annotated[str, StringConstraints(max_length=500)] | None = None


class CompletionInput(Input):
    reported: dict[str, Any] = Field(default_factory=dict, max_length=30)
    uncertain: bool = False


class CounterInput(Input):
    expected_revision: int = Field(ge=0, le=2**63 - 2)
    value: int = Field(ge=-(2**63), le=2**63 - 1)


class OrganizationPatch(Input):
    monthly_action_limit: int = Field(ge=1, le=1000000)


class MemberRoleInput(Input):
    role: Role


class WorkloadBinding(Input):
    subject: Annotated[str, StringConstraints(min_length=1, max_length=500)]


class PolicySimulation(Input):
    policy: PolicyInput
    action: ActionInput
