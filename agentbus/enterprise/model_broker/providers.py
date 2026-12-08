from __future__ import annotations

import asyncio
import ipaddress
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

import httpx
from pydantic import Field, StringConstraints, TypeAdapter

from ..audit import digest_json
from ..db import TENANT_PATTERN
from ..models import Identifier, Input
from .models import PROVIDER_TIMEOUT, ProviderKind

PROVIDER_PATHS = {
    "openai_compatible": "/v1/chat/completions",
    "azure_openai": "/openai/v1/chat/completions",
    "ollama": "/api/generate",
}
MAX_BODY_BYTES = 256 * 1024
ProviderModelName = Annotated[str, StringConstraints(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9_./:-]+$")]


class ProviderInput(Input):
    tenant_id: Annotated[str, StringConstraints(pattern=f"^{TENANT_PATTERN}$")]
    model_id: Identifier
    provider: ProviderKind
    endpoint: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    provider_model: ProviderModelName
    response_model: ProviderModelName | None = None
    credential_env: Annotated[str, StringConstraints(pattern=r"^[A-Z_][A-Z0-9_]{1,95}$")] | None = None


@dataclass(frozen=True)
class Provider:
    kind: ProviderKind
    endpoint: str
    provider_model: str
    response_model: str
    binding_digest: str
    secret: str | None = field(repr=False)

    def request(self, prompt: str, max_output_tokens: int) -> tuple[dict, dict]:
        headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
        if self.secret:
            if self.kind == "azure_openai":
                headers["api-key"] = self.secret
            else:
                headers["Authorization"] = "Bearer " + self.secret
        if self.kind == "ollama":
            payload = {
                "model": self.provider_model, "prompt": prompt, "stream": False,
                "options": {"num_predict": max_output_tokens},
            }
        else:
            payload = {
                "model": self.provider_model, "messages": [{"role": "user", "content": prompt}],
                "n": 1, "stream": False, "max_completion_tokens": max_output_tokens,
            }
        return headers, payload


ProviderBindings = dict[tuple[str, str], Provider]


def _loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def load_model_providers(path: str | None, *, preview: bool) -> ProviderBindings:
    if not path:
        return {}
    with Path(path).open("rb") as stream:
        data = stream.read(MAX_BODY_BYTES + 1)
    if len(data) > MAX_BODY_BYTES:
        raise ValueError("Model provider configuration exceeds its supported size")
    try:
        profiles = TypeAdapter(Annotated[list[ProviderInput], Field(max_length=500)]).validate_json(data)
    except ValueError:
        raise ValueError("Model provider configuration is invalid") from None
    credentials: dict[str, str] = {}
    bindings = {}
    for profile in profiles:
        try:
            endpoint = urlsplit(profile.endpoint)
            hostname = endpoint.hostname or ""
            port = endpoint.port
        except ValueError:
            raise ValueError("Invalid model provider endpoint") from None
        if (
            not hostname or endpoint.username is not None or endpoint.password is not None
            or endpoint.path != PROVIDER_PATHS[profile.provider]
            or port == 0 or any(ord(char) <= 32 or ord(char) > 126 for char in profile.endpoint)
            or any(char in profile.endpoint for char in ("?", "#", "\\", "%"))
            or (endpoint.scheme != "https" and not (preview and endpoint.scheme == "http" and _loopback(hostname)))
        ):
            raise ValueError("Invalid model provider endpoint")
        secret = None
        if profile.credential_env:
            if credentials.setdefault(profile.credential_env, profile.tenant_id) != profile.tenant_id:
                raise ValueError("A model provider credential variable may belong to one tenant")
            secret = os.environ.get(profile.credential_env)
            if not secret or len(secret) > 4096 or any(not 33 <= ord(char) <= 126 for char in secret):
                raise ValueError("A valid model provider credential is required")
        elif profile.provider == "azure_openai":
            raise ValueError("Azure OpenAI requires a server-side API key")
        key = (profile.tenant_id, profile.model_id)
        if key in bindings:
            raise ValueError("Duplicate tenant model binding")
        bindings[key] = Provider(profile.provider, profile.endpoint, profile.provider_model,
                                 profile.response_model or profile.provider_model,
                                 digest_json(profile.model_dump()), secret)
    return bindings


@dataclass(frozen=True)
class ProviderResult:
    outcome_code: str
    status: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    text: str | None = None


def _parse_usage(body: object, provider: Provider) -> tuple[int, int, str | None]:
    if not isinstance(body, dict) or body.get("model") != provider.response_model:
        raise ValueError("Invalid provider response identity")
    kind = provider.kind
    if kind == "ollama":
        if body.get("done") is not True:
            raise ValueError("Incomplete provider response")
        input_tokens, output_tokens = body.get("prompt_eval_count"), body.get("eval_count")
        content = body.get("response")
    else:
        usage = body.get("usage")
        if not isinstance(usage, dict):
            raise ValueError("Missing provider usage")
        input_tokens, output_tokens = usage.get("prompt_tokens"), usage.get("completion_tokens")
        choices = body.get("choices")
        if isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict):
            message = choices[0].get("message")
            content = message.get("content") if isinstance(message, dict) else None
        else:
            content = None
    for count in (input_tokens, output_tokens):
        if type(count) is not int or not 0 <= count <= 1_000_000:
            raise ValueError("Invalid provider token count")
    if kind != "ollama" and ("total_tokens" in usage and (
        type(usage["total_tokens"]) is not int or usage["total_tokens"] != input_tokens + output_tokens
    )):
        raise ValueError("Inconsistent provider token count")
    if not isinstance(content, str):
        content = None
    else:
        try:
            content.encode("utf-8")
        except UnicodeEncodeError:
            content = None
    return input_tokens, output_tokens, content


async def generate(
    client: httpx.AsyncClient, provider: Provider, prompt: str, max_output_tokens: int,
) -> ProviderResult:
    headers, payload = provider.request(prompt, max_output_tokens)
    status = None
    try:
        async with asyncio.timeout(PROVIDER_TIMEOUT):
            async with client.stream("POST", provider.endpoint, headers=headers, json=payload) as response:
                status = response.status_code
                if status != 200:
                    code = {
                        401: "provider_authentication_failed", 403: "provider_authentication_failed",
                        429: "provider_rate_limited",
                    }.get(status, "provider_http_failure")
                    # A proxy or compatible provider can produce an error after acceptance.
                    return ProviderResult(code, status)
                data = bytearray()
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    return ProviderResult("provider_unsupported_encoding", status)
                async for chunk in response.aiter_raw():
                    if len(data) + len(chunk) > MAX_BODY_BYTES:
                        return ProviderResult("provider_response_too_large", status)
                    data.extend(chunk)
            input_tokens, output_tokens, output = _parse_usage(json.loads(data), provider)
    except (TimeoutError, httpx.TimeoutException):
        return ProviderResult("provider_timeout", status)
    except httpx.RequestError:
        return ProviderResult("provider_transport_failure", status)
    except (ValueError, RecursionError):
        return ProviderResult("provider_usage_unavailable", status)
    return ProviderResult("provider_reported" if output is not None else "provider_no_text",
                          status, input_tokens, output_tokens, output)
