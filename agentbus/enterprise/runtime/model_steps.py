"""Private model workflow inputs and the broker's peer execution boundary."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from ..auth import IDENTIFIER_PATTERN, Principal
from ..db import TENANT_PATTERN
from ..gateway.wire import parse_json
from ..model_broker import _execute
from ..model_broker.models import PROVIDER_TIMEOUT, PromptInput
from ..model_broker.providers import Provider, ProviderResult
from ..model_broker.store import ModelBroker

MAX_CATALOG_BYTES = 4 * 1024 * 1024


def model_workflows_enabled() -> bool:
    return os.getenv("SYNDRA_ENTERPRISE_MODEL_WORKFLOWS") == "1"


def load_model_prompts(path: str) -> dict[tuple[str, str], str]:
    with Path(path).open("rb") as source:
        raw = source.read(MAX_CATALOG_BYTES + 1)
    if len(raw) > MAX_CATALOG_BYTES:
        raise ValueError("Model prompt catalog is too large")
    catalog = parse_json(raw)
    if not isinstance(catalog, dict) or not catalog or len(catalog) > 100:
        raise ValueError("Model prompt catalog requires valid tenants")
    prompts = {}
    for tenant, values in catalog.items():
        if not re.fullmatch(TENANT_PATTERN, tenant) or not isinstance(values, dict) or len(values) > 100:
            raise ValueError("Invalid model prompt catalog group")
        for reference, text in values.items():
            if not re.fullmatch(IDENTIFIER_PATTERN, reference):
                raise ValueError("Invalid model prompt reference")
            prompts[tenant, reference] = PromptInput.model_validate({"prompt": text}).prompt
    if not prompts:
        raise ValueError("Model prompt catalog is empty")
    return prompts


@dataclass(frozen=True)
class PreparedModel:
    principal: Principal
    row: dict
    provider: Provider = field(repr=False)
    prompt: str = field(repr=False)

    async def call(self, broker: ModelBroker) -> ProviderResult:
        async with httpx.AsyncClient(
            trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(PROVIDER_TIMEOUT, connect=3, pool=2),
        ) as transport:
            return await _execute(broker, transport, self.principal.tenant_id, self.row, self.provider, self.prompt)
