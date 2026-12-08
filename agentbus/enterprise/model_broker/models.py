from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, field_validator, model_validator

from ..models import Identifier, Input

ProviderKind = Literal["openai_compatible", "azure_openai", "ollama"]
RequestState = Literal["reserved", "dispatched", "uncertain", "settled", "cancelled", "expired"]
Revision = Annotated[int, Field(strict=True, ge=0, le=2**62)]
MeasuredTokens = Annotated[int, Field(strict=True, ge=0, le=1_000_000)]
MAX_OPEN_REQUESTS = 32
RESERVATION_SECONDS = 300
PROVIDER_TIMEOUT = 15
DISPATCH_LEASE_SECONDS = 30
LOCAL_DISPATCH_DEADLINE = "local_dispatch_deadline"


class BudgetInput(Input):
    expected_revision: Revision
    monthly_tokens: Annotated[int, Field(strict=True, ge=1, le=10**12)]
    monthly_nano_usd: Annotated[int, Field(strict=True, ge=0, le=9_000_000_000_000_000)]


class ModelPolicyInput(Input):
    expected_revision: Revision
    enabled: Annotated[bool, Field(strict=True)] = True
    max_input_tokens: Annotated[int, Field(strict=True, ge=64, le=65536)]
    max_output_tokens: Annotated[int, Field(strict=True, ge=1, le=16384)]
    input_nano_usd: Annotated[int, Field(strict=True, ge=0, le=10_000_000)]
    output_nano_usd: Annotated[int, Field(strict=True, ge=0, le=10_000_000)]


class PromptInput(Input):
    prompt: Annotated[str, StringConstraints(min_length=1, max_length=65536)]

    @field_validator("prompt")
    @classmethod
    def prompt_utf8(cls, value: str) -> str:
        try:
            size = len(value.encode("utf-8"))
        except UnicodeEncodeError:
            raise ValueError("Prompt must be valid UTF-8") from None
        if size > 65536:
            raise ValueError("Prompt exceeds the byte limit")
        return value


class ReserveInput(PromptInput):
    model_id: Identifier
    idempotency_key: Identifier
    max_output_tokens: Annotated[int, Field(strict=True, ge=1, le=16384)]


class ReconcileInput(Input):
    outcome: Literal["accepted", "not_accepted"]
    input_tokens: MeasuredTokens
    output_tokens: MeasuredTokens
    evidence_reference: Annotated[str, StringConstraints(min_length=1, max_length=160,
                                                          pattern=r"^[A-Za-z0-9._:/-]+$")]

    @model_validator(mode="after")
    def no_usage_for_confirmed_rejection(self):
        if self.outcome == "not_accepted" and (self.input_tokens or self.output_tokens):
            raise ValueError("A confirmed non-acceptance must have zero usage")
        return self


class ModelPolicyView(BaseModel):
    model_id: str
    revision: int
    enabled: bool
    max_input_tokens: int
    max_output_tokens: int
    input_nano_usd: int
    output_nano_usd: int
    created_at: datetime


class ProviderOutcomeView(BaseModel):
    outcome_code: str
    provider_status: int | None
    updated_at: datetime


class CatalogModelView(BaseModel):
    model_id: str
    provider: ProviderKind
    policy: ModelPolicyView | None
    enabled: bool
    last_outcome: ProviderOutcomeView | None


class ModelCatalogView(BaseModel):
    items: list[CatalogModelView]


class BudgetLimitsView(BaseModel):
    revision: int
    monthly_tokens: int
    monthly_nano_usd: int


class BudgetUsageView(BaseModel):
    month: date
    held_tokens: int
    held_nano_usd: int
    used_tokens: int
    used_nano_usd: int


class ModelBudgetView(BaseModel):
    budget: BudgetLimitsView | None
    usage: BudgetUsageView | None


class ModelRequestView(BaseModel):
    id: str
    agent_id: str
    project: str
    environment: str
    model_id: str
    provider: ProviderKind
    price_revision: int
    month: date
    input_token_ceiling: int
    output_token_ceiling: int
    reserved_tokens: int
    reserved_nano_usd: int
    state: RequestState
    cancel_requested: bool
    expires_at: datetime
    dispatch_deadline: datetime | None
    dispatch_policy_version: int | None
    input_tokens: int | None
    output_tokens: int | None
    actual_nano_usd: int | None
    usage_source: Literal["provider_reported", "operator_attested"] | None
    output_digest: str | None
    provider_status: int | None
    outcome_code: str | None
    evidence_digest: str | None
    created_at: datetime
    updated_at: datetime


class ModelDispatchView(ModelRequestView):
    output: str | None = None


class ModelRequestsView(BaseModel):
    items: list[ModelRequestView]
