"""Operator-owned MCP routes and reviewed tool metadata."""

from __future__ import annotations

import hashlib
import ipaddress
import os
import re
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from .wire import json_bytes, parse_json


_OBJECT_SCHEMA = {"type": "object", "additionalProperties": False}
_HEADER_TOKEN = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_TOOL_NAME = r"^[A-Za-z0-9_.-]{1,128}$"
_CONNECTOR_NAME = r"^[a-z0-9][a-z0-9_-]{0,63}$"
_TYPE = {"tools/call": "tools", "resources/read": "resources", "prompts/get": "prompts"}


def parameter_headers(schema: dict[str, Any]) -> dict[str, tuple[str, ...]]:
    """Get reviewed parameter-to-header bindings, rejecting ambiguous annotations."""
    output: dict[str, tuple[str, ...]] = {}

    def visit(node: object, path: tuple[str, ...] | None = ()) -> None:
        if not isinstance(node, dict):
            if isinstance(node, list):
                for item in node:
                    visit(item, None)
            return
        for key, value in node.items():
            if key in {"$ref", "$dynamicRef", "$recursiveRef", "$id"}:
                raise ValueError("Catalog schemas must be self-contained without references")
            if key == "x-mcp-header":
                if (
                    not path
                    or not isinstance(value, str)
                    or len(value) > 64
                    or not _HEADER_TOKEN.fullmatch(value)
                    or node.get("type") not in ("integer", "string", "boolean")
                    or value.lower() in output
                ):
                    raise ValueError("Invalid MCP header annotation")
                output[value.lower()] = path
            if key == "properties" and isinstance(value, dict) and path is not None:
                for name, prop in value.items():
                    visit(prop, (*path, name))
            elif key != "x-mcp-header":
                visit(value, None)

    visit(schema)
    return output


def _validated_schema(schema: dict[str, Any]) -> dict[str, Any]:
    if schema.get("$schema") not in {None, "https://json-schema.org/draft/2020-12/schema"}:
        raise ValueError("Only JSON Schema 2020-12 is supported")
    if schema.get("type") != "object":
        raise ValueError("Catalog schemas must describe JSON objects")
    parameter_headers(schema)
    Draft202012Validator.check_schema(schema)
    return schema


class _CatalogModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Tool(_CatalogModel):
    name: str = Field(pattern=_TOOL_NAME)
    description: str = Field(default="", max_length=2000)
    input_schema: dict[str, Any] = Field(default_factory=lambda: dict(_OBJECT_SCHEMA))
    output_schema: dict[str, Any] | None = None
    risk: Literal["read_only", "consequential"] = "consequential"
    revision: str = Field(min_length=1, max_length=100)

    @field_validator("input_schema", "output_schema")
    @classmethod
    def validate_schema(cls, schema: dict[str, Any] | None) -> dict[str, Any] | None:
        return _validated_schema(schema) if schema is not None else None

    def catalog_entry(self) -> dict[str, Any]:
        entry = {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
            "annotations": {"readOnlyHint": self.risk == "read_only"},
        }
        if self.output_schema is not None:
            entry["outputSchema"] = self.output_schema
        return entry


class Resource(_CatalogModel):
    uri: str = Field(min_length=1, max_length=300)
    name: str = Field(min_length=1, max_length=128)
    description: str = Field(default="", max_length=2000)
    mimeType: str | None = Field(default=None, max_length=100)

    def catalog_entry(self) -> dict[str, Any]:
        return self.model_dump(exclude_none=True)


class PromptArgument(_CatalogModel):
    name: str = Field(pattern=_TOOL_NAME)
    description: str = Field(default="", max_length=1000)
    required: bool = False


class Prompt(_CatalogModel):
    name: str = Field(pattern=_TOOL_NAME)
    description: str = Field(default="", max_length=2000)
    arguments: tuple[PromptArgument, ...] = Field(default=(), max_length=64)

    @model_validator(mode="after")
    def unique_arguments(self) -> Prompt:
        if len({arg.name for arg in self.arguments}) != len(self.arguments):
            raise ValueError("Duplicate MCP prompt argument")
        return self

    def catalog_entry(self) -> dict[str, Any]:
        return self.model_dump()

    def input_schema(self) -> dict[str, Any]:
        return {
            **_OBJECT_SCHEMA,
            "properties": {item.name: {"type": "string"} for item in self.arguments},
            "required": [item.name for item in self.arguments if item.required],
        }


class Connector(_CatalogModel):
    tenant: str = Field(min_length=1, max_length=128)
    name: str = Field(pattern=_CONNECTOR_NAME)
    endpoint: str = Field(min_length=1, max_length=2048)
    credential_env: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]{0,127}$")
    revision: str = Field(min_length=1, max_length=100)
    enabled: bool = True
    allow_private: bool = False
    allow_development_http: bool = False
    tools: tuple[Tool, ...] = Field(default=(), max_length=128)
    resources: tuple[Resource, ...] = Field(default=(), max_length=128)
    allow_resource_subscriptions: bool = False
    prompts: tuple[Prompt, ...] = Field(default=(), max_length=128)
    timeout_seconds: float = Field(default=15, gt=0, le=120)
    max_response_bytes: int = Field(default=524288, ge=1024, le=4194304)
    max_inflight: int = Field(default=12, ge=1, le=100)
    requests_per_minute: int = Field(default=120, ge=1, le=10000)

    @model_validator(mode="after")
    def validate_boundary(self) -> Connector:
        if self.endpoint != self.endpoint.strip() or any(ord(c) < 33 for c in self.endpoint):
            raise ValueError("MCP endpoint contains prohibited characters")
        endpoint = urlsplit(self.endpoint)
        if (
            endpoint.scheme not in ("https", "http")
            or not endpoint.hostname
            or endpoint.username is not None
            or endpoint.password is not None
            or endpoint.fragment
            or endpoint.query
            or endpoint.port == 0
        ):
            raise ValueError("MCP endpoints must be pinned HTTP(S) origins with an optional path")
        address = ipaddress.ip_address(endpoint.hostname)
        if (
            getattr(address, "ipv4_mapped", None) is not None
            or getattr(address, "scope_id", None) is not None
            or address.is_unspecified
            or address.is_link_local
            or address.is_multicast
            or address.is_reserved
        ):
            raise ValueError("Prohibited MCP upstream address")
        if not address.is_global and not (address.is_private and self.allow_private):
            raise ValueError("Private MCP upstreams require explicit operator approval")
        if endpoint.scheme == "http" and not (
            address.is_private and self.allow_private and self.allow_development_http
        ):
            raise ValueError("MCP upstreams require HTTPS outside explicitly approved development")
        for names in (
            [entry.name for entry in self.tools],
            [entry.uri for entry in self.resources],
            [entry.name for entry in self.prompts],
        ):
            if len(names) != len(set(names)):
                raise ValueError("Duplicate entry in MCP connector catalog")
        if self.allow_resource_subscriptions and not self.resources:
            raise ValueError("MCP resource subscriptions require a reviewed resource")
        return self

    @property
    def fingerprint(self) -> str:
        profile = self.model_dump(mode="json")
        if not self.allow_resource_subscriptions:
            profile.pop("allow_resource_subscriptions")
        return hashlib.sha256(json_bytes(profile, sort_keys=True)).hexdigest()

    def entries(self, method: str) -> tuple[Tool | Resource | Prompt, ...]:
        return getattr(self, _TYPE[method])

    def credential(self) -> SecretStr | None:
        if self.credential_env is None:
            return None
        value = os.environ.get(self.credential_env)
        if not value or len(value) > 8192 or not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", value):
            raise ValueError("Unavailable upstream MCP credential")
        return SecretStr(value)


def load_connectors(path: str | os.PathLike[str] | None) -> tuple[Connector, ...]:
    """Load the catalog once at startup from an operator-owned, secret-free file."""
    if not path:
        return ()
    with Path(path).open("rb") as source:
        data = source.read(1048577)
    if len(data) > 1048576:
        raise ValueError("MCP connector catalog exceeds one MiB")
    rows = parse_json(data.removeprefix(b"\xef\xbb\xbf"))
    if not isinstance(rows, list) or len(rows) > 200:
        raise ValueError("MCP connector catalog requires up to 200 records")
    connectors = tuple(Connector.model_validate(row) for row in rows)
    if len({(item.tenant, item.name) for item in connectors}) != len(connectors):
        raise ValueError("MCP route names must be unique within each tenant")
    return connectors
