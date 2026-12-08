from __future__ import annotations

from datetime import datetime
from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Literal

from pydantic import Field, JsonValue, model_validator

from ..models import ApprovalRole, Identifier, Input
from .models import DigestPayload, canonical_bytes

DEFAULT_POOL = "default"
DIGEST_HANDLERS = ("digest.verify.v1", "digest.verify_dependencies.v1")
COUNTER_HANDLER = "action.counter.execute.v1"
VERIFIED_EFFECT_HANDLER = "action.connector.execute.v1"
MODEL_HANDLER = "model.reservation.execute.v1"
MODEL_POOL = "model-reservations"
ACTION_HANDLERS = (COUNTER_HANDLER, VERIFIED_EFFECT_HANDLER)
ACTION_RESERVATIONS = {
    COUNTER_HANDLER: "runtime_counter_actions",
    VERIFIED_EFFECT_HANDLER: "runtime_verified_effect_actions",
}
WORKFLOW_START_ROLES = ("owner", "admin", "operator", "developer", "service_agent")
Fingerprint = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class Step(Input):
    id: Identifier
    depends_on: list[Identifier] = Field(default_factory=list, max_length=31)
    pool: Identifier = DEFAULT_POOL
    priority: int = Field(default=0, ge=-100, le=100, strict=True)
    max_attempts: int = Field(default=3, ge=1, le=5, strict=True)
    approval_role: ApprovalRole | None = None


class DigestStep(Step):
    kind: Literal["digest.verify.v1"]
    payload: DigestPayload


class DependencyPayload(Input):
    expected_sha256: Fingerprint


class DependencyDigestStep(Step):
    kind: Literal["digest.verify_dependencies.v1"]
    payload: DependencyPayload


class CounterStep(Step):
    kind: Literal["action.counter.execute.v1"]
    payload: Input = Field(default_factory=Input)


class VerifiedEffectStep(Step):
    kind: Literal["action.connector.execute.v1"]
    pool: Literal["verified-effects"] = "verified-effects"
    payload: Input = Field(default_factory=Input)


class ModelStepPayload(Input):
    model_id: Identifier
    prompt_ref: Identifier


class ModelStep(Step):
    kind: Literal["model.reservation.execute.v1"]
    pool: Literal["model-reservations"] = MODEL_POOL
    payload: ModelStepPayload


class Definition(Input):
    name: str = Field(min_length=1, max_length=120)
    steps: list[Annotated[
        DigestStep | DependencyDigestStep | CounterStep | VerifiedEffectStep | ModelStep, Field(discriminator="kind"),
    ]] = Field(
        min_length=1, max_length=32
    )

    @model_validator(mode="after")
    def validate_graph(self) -> Definition:
        known = {step.id for step in self.steps}
        if len(known) != len(self.steps):
            raise ValueError("step IDs must be unique")
        graph = {}
        for step in self.steps:
            dependencies = set(step.depends_on)
            if len(dependencies) != len(step.depends_on) or not dependencies <= known:
                raise ValueError("dependencies must be distinct workflow step IDs")
            if isinstance(step, DependencyDigestStep) and not dependencies:
                raise ValueError("dependency digests require at least one prerequisite")
            graph[step.id] = step.depends_on
        try:
            TopologicalSorter(graph).prepare()
        except CycleError as exc:
            raise ValueError("workflow dependencies must be acyclic") from exc
        if len(canonical_bytes(self.model_dump(mode="json"))) > 240 * 1024:
            raise ValueError("workflow definition exceeds the 240 KiB limit")
        return self


class DefinitionWrite(Definition):
    expected_revision: int = Field(ge=0, lt=2_147_483_647, strict=True)


class DefinitionRevision(Input):
    id: str
    revision: int
    fingerprint: str
    created_at: datetime
    definition: Definition


class DefinitionSummary(Input):
    id: str
    revision: int
    name: str
    fingerprint: str
    created_at: datetime


class DefinitionPage(Input):
    items: list[DefinitionSummary]


class CounterBinding(Input):
    action_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    fingerprint: Fingerprint


ModelRequestId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class Launch(Input):
    definition_id: Identifier
    revision: int = Field(ge=1, le=2_147_483_647, strict=True)
    idempotency_key: str = Field(min_length=8, max_length=150, pattern=r"^[A-Za-z0-9_.:-]+$")
    attempt_budget: int = Field(ge=1, le=160, strict=True)
    deadline_seconds: int = Field(default=3600, ge=1, le=86400, strict=True)
    action_bindings: dict[Identifier, CounterBinding] = Field(default_factory=dict, max_length=32)
    model_request_bindings: dict[Identifier, ModelRequestId] = Field(default_factory=dict, max_length=32)


class Run(Input):
    id: str
    definition_id: str
    revision: int
    requester_id: str
    attempt_budget: int
    deadline_seconds: int
    deadline_at: datetime
    stop_reason: Literal["deadline_exceeded", "requester_revoked"] | None
    status: Literal["running", "succeeded", "failed", "cancelled", "uncertain"]
    paused: bool
    cancel_requested: bool
    created_at: datetime
    updated_at: datetime


class StepStatus(Input):
    id: str
    workflow_step: str
    worker_pool: str
    kind: str
    status: Literal["queued", "running", "succeeded", "failed", "cancelled", "uncertain"]
    attempt: int
    fence: int
    approval_role: ApprovalRole | None
    approval_fingerprint: str | None
    action_binding: CounterBinding | None = None
    model_request_id: ModelRequestId | None = None
    result: dict[str, JsonValue] | None
    error_code: str | None


class RunDetail(Run):
    steps: list[StepStatus]


class RunPage(Input):
    items: list[Run]


class Vote(Input):
    fingerprint: Fingerprint
    decision: Literal["approve", "reject"]


class WorkerRecord(Input):
    id: str
    pool: str
    registered_at: datetime
    last_seen_at: datetime


class WorkerPage(Input):
    items: list[WorkerRecord]
