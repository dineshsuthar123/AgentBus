"""Versioned, single-host reservations at the Azure SDK's actual HTTP boundary."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentbus.models.azure_openai import normalize_azure_v1_endpoint
from agentbus.models.types import ModelRole

from .evidence import require

MANIFEST = "SYNDRA_AZURE_BUDGET"
PIN = "SYNDRA_AZURE_REVIEWED_SHA256"
MAX_CALLS = 8
MAX_NANO_USD = 2_560_000_000
Digest = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]
Name = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")]
Positive = Annotated[int, Field(gt=0, le=10_000_000)]


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def encode(value):
    return json.dumps(
        value, sort_keys=True, allow_nan=False, separators=(",", ":")
    ).encode()


def persist(path, data):
    with path.open("xb") as file:
        file.write(encode(data))
        file.flush()
        os.fsync(file.fileno())


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Route(Contract):
    deployment: Name
    model: Name
    version: Name
    response_model: Name
    sku: Literal["GlobalStandard", "Standard", "DataZoneStandard"]
    region: Name
    context_limit: Positive
    input_limit: Positive
    output_limit: Positive
    output_parameter: Literal["max_output_tokens", "max_completion_tokens"]


class Rates(Contract):
    """Integer USD per billion tokens, equivalently nano-USD per token."""

    input: Positive
    cached_input: Positive
    output: Positive
    reasoning: Positive

    def upper_nano_usd(self, incoming, outgoing):
        return incoming * max(self.input, self.cached_input) + outgoing * max(
            self.output, self.reasoning
        )


class Budget(Contract):
    version: Literal["syndra.azure-budget.v2"]
    case: Literal[
        "padding",
        "release-azure-calculator",
        "docs",
        "line-breaks",
        "refactor",
        "reject",
    ]
    system: Literal["Windows", "Linux"]
    host_sha256: Digest
    utf8_mode: int = Field(ge=0, le=1)
    wheel_sha256: Digest
    source_sha: str = Field(pattern="^[0-9a-f]{40}$")
    endpoint_sha256: Digest
    api_mode: Literal["responses", "chat_completions"]
    routes: dict[str, Route]
    request_limit: int = Field(ge=1, le=MAX_CALLS)
    logical_tokens: Positive | None = None
    wire_bytes: Positive
    framing_tokens: Positive
    generation_tokens: Positive
    rates_nano_usd: Rates
    authorized_nano_usd: int = Field(gt=0, le=MAX_NANO_USD)
    expires: datetime
    # Independent operator records must cover the exact SKU, locked deployment,
    # serialization overhead, price tiers and any ancillary charges.
    deployment_record_sha256: Digest
    text_only_contract_sha256: Digest
    approval_id: Name

    @property
    def input_tokens(self):
        return self.wire_bytes + self.framing_tokens

    @property
    def nano_usd(self):
        return self.rates_nano_usd.upper_nano_usd(
            self.input_tokens, self.generation_tokens
        )

    @model_validator(mode="after")
    def limits(self):
        require(self.expires.tzinfo is not None, "Expiration must be timezone aware")
        require(set(self.routes) == {r.value for r in ModelRole}, "Incomplete routes")
        aliases = {}
        for route in self.routes.values():
            require(
                aliases.setdefault(route.deployment, route) == route,
                "Conflicting alias",
            )
            require(
                route.output_parameter
                == (
                    "max_output_tokens"
                    if self.api_mode == "responses"
                    else "max_completion_tokens"
                )
                and not (
                    route.model == "gpt-5.3-codex" and self.api_mode != "responses"
                )
                and route.input_limit >= self.input_tokens
                and route.output_limit >= self.generation_tokens
                and route.context_limit >= self.input_tokens + self.generation_tokens,
                "Unsupported API parameter or context limit",
            )
        require(
            self.nano_usd * self.request_limit <= self.authorized_nano_usd,
            "Cost ceiling",
        )
        return self

    def check_host(self, case):
        require(
            self.case == case
            and self.system == platform.system()
            and self.utf8_mode == sys.flags.utf8_mode
            and self.host_sha256 == digest(platform.node().encode())
            and self.expires > datetime.now(UTC),
            "Budget expired or belongs to a different case, host or UTF-8 mode",
        )


class Deployments(Contract):
    """Reviewed, redacted ARM deployment snapshot pinned through the run."""

    observed_at: datetime
    endpoint_sha256: Digest
    version_upgrade_option: Literal["NoAutoUpgrade"]
    routes: dict[str, Route]


class PriceContract(Contract):
    """Subscription owner attests these bounds for the exact reviewed routes."""

    valid_until: datetime
    deployment_record_sha256: Digest
    billing: Literal["text-token-only-no-additional-charges"]
    input_bound: Literal["utf8-wire-bytes-plus-framing"]
    framing_tokens: Positive
    rates_nano_usd: Rates
    price_sheet_sha256: Digest


def reviewed(case):
    path = Path(os.environ[MANIFEST])
    require(
        path.is_absolute() and path.stat().st_size <= 32768,
        "Invalid budget path or size",
    )
    raw = path.read_bytes()
    require(digest(raw) == os.environ[PIN], "Unreviewed budget")
    budget = Budget.model_validate_json(raw)
    budget.check_host(case)
    require(
        budget.approval_id != "offline-only"
        and budget.source_sha != "0" * 40
        and budget.wheel_sha256 != "0" * 64,
        "Sizing draft cannot authorize live use",
    )
    records = {}
    for field in ("deployment_record", "text_only_contract", "price_sheet"):
        # The reviewed digest comes from outside this directory. Never copy raw
        # billing or subscription evidence into the portable campaign bundle.
        record = path.with_name(field + ".json")
        require(0 < record.stat().st_size <= 1_048_576, "Invalid budget substantiation")
        records[field] = record.read_bytes()
    mapping = Deployments.model_validate_json(records["deployment_record"])
    terms = PriceContract.model_validate_json(records["text_only_contract"])
    now = datetime.now(UTC)
    require(
        digest(records["deployment_record"])
        == budget.deployment_record_sha256
        == terms.deployment_record_sha256
        and digest(records["text_only_contract"]) == budget.text_only_contract_sha256
        and digest(records["price_sheet"]) == terms.price_sheet_sha256
        and mapping.observed_at.tzinfo is not None
        and now - timedelta(hours=1) <= mapping.observed_at <= now
        and mapping.routes == budget.routes
        and mapping.endpoint_sha256 == budget.endpoint_sha256
        and terms.valid_until.tzinfo is not None
        and terms.valid_until >= budget.expires
        and terms.framing_tokens <= budget.framing_tokens
        and terms.rates_nano_usd == budget.rates_nano_usd,
        "Missing, stale or changed pricing or deployment evidence",
    )
    return budget


def endpoint_identity(endpoint):
    normalized = normalize_azure_v1_endpoint(endpoint)
    require(
        re.fullmatch(
            r"[a-zA-Z0-9-]+\.(openai|services\.ai)\.azure\.com",
            urlsplit(normalized).netloc,
        ),
        "Unexpected Azure destination",
    )
    return normalized


def reservation(budget, number, role, size):
    return {
        "budget_sha256": digest(encode(budget.model_dump(mode="json"))),
        "sequence": number,
        "role": role,
        "deployment": budget.routes[role].deployment,
        "wire_bytes": size,
        "reserved_nano_usd": budget.nano_usd,
        "reserved_tokens": budget.input_tokens + budget.generation_tokens,
    }


def reconcile(budget, number, role, response):
    chat = budget.api_mode == "chat_completions"
    model = budget.routes[role]
    require(
        response.get("model") == model.response_model,
        "Returned model differs",
    )
    usage = response["usage"]
    inputs, outputs = (
        ("prompt_tokens", "completion_tokens")
        if chat
        else ("input_tokens", "output_tokens")
    )
    incoming, outgoing, total = usage[inputs], usage[outputs], usage["total_tokens"]
    cached = (usage.get(inputs + "_details") or {}).get("cached_tokens", 0)
    reasoning = (usage.get(outputs + "_details") or {}).get("reasoning_tokens", 0)
    require(
        all(
            type(n) is int and n >= 0
            for n in (incoming, outgoing, total, cached, reasoning)
        )
        and cached <= incoming <= budget.input_tokens
        and reasoning <= outgoing <= budget.generation_tokens
        and 0 < total == incoming + outgoing,
        "Missing, inconsistent or excessive usage",
    )
    finished = (
        len(response["choices"]) == 1
        and response["choices"][0]["finish_reason"] == "stop"
        if chat
        else response.get("status") == "completed"
    )
    return {
        "sequence": number,
        "model": response["model"],
        "input": incoming,
        "output": outgoing,
        "total": total,
        "cached": cached,
        "reasoning": reasoning,
        "completed": finished,
    }


class Ledger:
    """A reservation slot is consumed forever, even after an uncertain send."""

    def __init__(self, path, endpoint, budget):
        self.path = path
        self.expected = endpoint_identity(endpoint)
        self.budget = budget
        require(
            digest(self.expected.encode()) == budget.endpoint_sha256, "Endpoint differs"
        )

    @property
    def requests(self):
        return len(list(self.path.glob("request-*.json")))

    def reserve(self, request, role):
        budget = self.budget
        require(budget.expires > datetime.now(UTC), "Budget expired")
        route = budget.routes[role]
        chat = budget.api_mode == "chat_completions"
        require(
            request.method == "POST"
            and str(request.url)
            == self.expected + ("chat/completions" if chat else "responses")
            and 0 < len(request.content) <= budget.wire_bytes,
            "Unexpected Azure destination or oversized request",
        )
        body = json.loads(request.content)
        allowed = {"model", route.output_parameter, "store", "metadata"}
        if chat:
            allowed.update({"messages", "response_format"})
            messages = body["messages"]
            require(
                [m["role"] for m in messages] in (["user"], ["system", "user"])
                and all(
                    set(m) == {"role", "content"} and isinstance(m["content"], str)
                    for m in messages
                ),
                "Only local text messages allowed",
            )
        else:
            allowed.update({"input", "instructions", "text"})
            require(
                isinstance(body["input"], str)
                and isinstance(body.get("instructions", ""), str),
                "Only local text input allowed",
            )
        require(
            body.keys() <= allowed
            and body["model"] == route.deployment
            and body.get("store") is False
            and type(body.get(route.output_parameter)) is int
            and body[route.output_parameter] == budget.generation_tokens,
            "Unexpected deployment, parameter or generation limit",
        )
        # Exclusive creation works across threads and local worker processes.
        # A partial file from a killed writer cannot release its reservation.
        for number in range(1, budget.request_limit + 1):
            try:
                persist(
                    self.path / f"request-{number}.json",
                    reservation(budget, number, role, len(request.content)),
                )
            except FileExistsError:
                continue
            request.extensions["syndra_reservation"] = (number, role)
            return
        raise ValueError("Request cap")

    def record(self, response):
        number, role = response.request.extensions["syndra_reservation"]
        require(response.status_code == 200, "Unexpected Azure HTTP status")
        response.read()
        receipt = reconcile(self.budget, number, role, response.json())
        persist(self.path / f"usage-{number}.json", receipt)
        require(receipt["completed"], "Azure response incomplete")

    def summary(self):
        count = self.requests
        receipts = [json.loads(p.read_bytes()) for p in self.path.glob("usage-*.json")]
        return {
            "requests": count,
            "reserved_nano_usd": self.budget.nano_usd * count,
            "reserved_tokens": (
                self.budget.input_tokens + self.budget.generation_tokens
            )
            * count,
            "unreconciled": count - len(receipts),
            "completed": sum(r["completed"] for r in receipts),
            "wire_reported_tokens": sum(r["total"] for r in receipts),
        }

    def verify(self, report):
        count = self.requests
        require(
            0 < count <= self.budget.request_limit
            and encode({k: report[k] for k in self.summary()}) == encode(self.summary())
            and report["wire_reported_tokens"] == report["reported_tokens"]
            and report["unreconciled"] == 0
            and report["completed"] == count,
            "Azure reservation count, usage or completion mismatch",
        )
        roles = set()
        for i in range(1, count + 1):
            data = json.loads((self.path / f"request-{i}.json").read_bytes())
            size, role = data["wire_bytes"], data["role"]
            roles.add(role)
            require(
                type(size) is int
                and 0 < size <= self.budget.wire_bytes
                and encode(data) == encode(reservation(self.budget, i, role, size)),
                "Invalid reservation",
            )
            usage = json.loads((self.path / f"usage-{i}.json").read_bytes())
            route = self.budget.routes[role]
            require(
                type(usage["sequence"]) is int
                and usage["sequence"] == i
                and usage["completed"] is True
                and usage["model"] == route.response_model
                and all(
                    type(usage[k]) is int
                    for k in ("input", "output", "total", "cached", "reasoning")
                )
                and 0 <= usage["cached"] <= usage["input"] <= self.budget.input_tokens
                and 0
                <= usage["reasoning"]
                <= usage["output"]
                <= self.budget.generation_tokens
                and 0 < usage["total"] == usage["input"] + usage["output"],
                "Invalid Azure usage",
            )
        require({"planner", "coder", "reviewer"} <= roles, "Missing Azure role")
