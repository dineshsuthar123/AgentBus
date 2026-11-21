from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Annotated, Any, ClassVar, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, model_validator

CORE = "urn:ietf:params:scim:schemas:core:2.0:"
MESSAGES = "urn:ietf:params:scim:api:messages:2.0:"
USER = CORE + "User"
GROUP = CORE + "Group"
PATCH = MESSAGES + "PatchOp"
SCIM_MEDIA = "application/scim+json"
MAX_PAGE = 200
MAX_MEMBERS = 500
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255, pattern=r"^[^\x00-\x1f\x7f]+$")]
ResourceId = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")]


class ScimError(HTTPException):
    def __init__(self, status: int, detail: str, scim_type: str | None = None):
        super().__init__(status, detail)
        self.scim_type = scim_type


class ScimModel(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_by_name=True)
    readonly: ClassVar[frozenset[str]] = frozenset()

    @model_validator(mode="before")
    @classmethod
    def normalize_keys(cls, data: Any):
        if not isinstance(data, dict):
            return data
        names = {(field.alias or name).lower(): field.alias or name for name, field in cls.model_fields.items()}
        normalized = {}
        for key, value in data.items():
            if key.lower() in cls.readonly:
                continue
            canonical = names.get(key.lower(), key)
            if canonical in normalized:
                raise ValueError("Repeated attribute")
            normalized[canonical] = value
        return normalized


class ScimName(ScimModel):
    formatted: Label | None = None
    familyName: Label | None = None
    givenName: Label | None = None
    middleName: Label | None = None
    honorificPrefix: Label | None = None
    honorificSuffix: Label | None = None


class ScimValue(ScimModel):
    value: Label
    type: Label | None = None
    display: Label | None = None
    primary: StrictBool | None = None


class Member(ScimModel):
    readonly = frozenset({"display", "$ref"})
    value: ResourceId
    type: Literal["User"] = "User"


class UserInput(ScimModel):
    readonly = frozenset({"id", "meta", "groups"})
    schemas: list[Literal[USER]] = Field(min_length=1, max_length=1)
    userName: Label
    externalId: Label | None = None
    active: StrictBool | None = None
    name: ScimName | None = None
    displayName: Label | None = None
    nickName: Label | None = None
    title: Label | None = None
    userType: Label | None = None
    preferredLanguage: Label | None = None
    locale: Label | None = None
    timezone: Label | None = None
    emails: list[ScimValue] | None = Field(None, max_length=25)
    phoneNumbers: list[ScimValue] | None = Field(None, max_length=25)

    @model_validator(mode="after")
    def primary_values(self):
        for values in (self.emails, self.phoneNumbers):
            if values and sum(value.primary is True for value in values) > 1:
                raise ValueError("Only one primary value is permitted")
        return self


class GroupInput(ScimModel):
    readonly = frozenset({"id", "meta"})
    schemas: list[Literal[GROUP]] = Field(min_length=1, max_length=1)
    displayName: Label
    externalId: Label | None = None
    members: list[Member] = Field(default_factory=list, max_length=MAX_MEMBERS)


class Change(ScimModel):
    op: Annotated[str, StringConstraints(min_length=1, max_length=10)]
    path: Annotated[str, StringConstraints(min_length=1, max_length=500)] | None = None
    value: Any = None


class PatchInput(ScimModel):
    schemas: list[Literal[PATCH]] = Field(min_length=1, max_length=1)
    Operations: list[Change] = Field(min_length=1, max_length=50)


class SearchInput(ScimModel):
    schemas: list[Literal[MESSAGES + "SearchRequest"]] = Field(min_length=1, max_length=1)
    filter: str | None = None
    attributes: list[str] | None = Field(None, max_length=50)
    excludedAttributes: list[str] | None = Field(None, max_length=50)
    sortBy: str | None = None
    sortOrder: str | None = None
    startIndex: int = 1
    count: int = 100


class CredentialInput(ScimModel):
    label: Label
    ttl_hours: int = Field(default=24, ge=1, le=720)


def projection(
    value: dict, attributes: tuple[str, ...], excluded: tuple[str, ...], *, schema: str
) -> dict:
    if attributes and excluded:
        raise ScimError(400, "Use attributes or excludedAttributes", "invalidValue")
    if not attributes and not excluded:
        return value

    def paths(fields):
        result = {}
        for field in fields:
            field = unqualify(field, schema)
            parent, _, child = field.partition(".")
            result.setdefault(parent, set()).add(child)
        return result

    fields = paths(attributes or excluded)
    result = {}
    for key, item in value.items():
        if key in ("id", "schemas"):
            result[key] = item
            continue
        selected = fields.get(key.lower(), set())
        if attributes and not selected or excluded and "" in selected:
            continue
        if selected and "" not in selected:
            def children(child):
                if not isinstance(child, dict):
                    return child
                return {k: v for k, v in child.items() if (k.lower() in selected) == bool(attributes)}

            if isinstance(item, dict):
                item = children(item)
            elif isinstance(item, list):
                item = [children(enumerated) for enumerated in item]
        result[key] = item
    return result


def unqualify(path: str, schema: str) -> str:
    lowered = path.lower()
    prefix = schema.lower() + ":"
    return lowered[len(prefix):] if lowered.startswith(prefix) else lowered


STRING = "string"
EXACT = "exact"
BOOLEAN = "boolean"
DATE = "date"
USER_FIELDS = {
    "id": ("r.id", EXACT),
    "username": ("r.scim_user_name", STRING),
    "externalid": ("r.scim_external_id", EXACT),
    "active": ("r.enabled", BOOLEAN),
    "meta.created": ("r.created_at", DATE),
    "meta.lastmodified": ("COALESCE(r.scim_updated_at, r.created_at)", DATE),
    **{field.lower(): (f"r.scim_profile->>'{field}'", STRING) for field in (
        "displayName", "nickName", "title", "userType", "preferredLanguage", "locale", "timezone"
    )},
    **{f"name.{field.lower()}": (f"r.scim_profile->'name'->>'{field}'", STRING) for field in ScimName.model_fields},
}
GROUP_FIELDS = {
    "id": ("r.id", EXACT),
    "displayname": ("r.display_name", STRING),
    "externalid": ("r.external_id", EXACT),
    "meta.created": ("r.created_at", DATE),
    "meta.lastmodified": ("r.updated_at", DATE),
}
_VALUE_FIELDS = {
    "value": ("m.item->>'value'", STRING), "type": ("m.item->>'type'", STRING),
    "display": ("m.item->>'display'", STRING), "primary": ("(m.item->>'primary')::boolean", BOOLEAN),
}
USER_VALUES = {
    attr.lower(): (f"SELECT 1 FROM jsonb_array_elements(r.scim_profile->'{attr}') AS m(item) WHERE ", _VALUE_FIELDS)
    for attr in ("emails", "phoneNumbers")
}
GROUP_VALUES = {
    "members": (
        "SELECT 1 FROM scim_group_members AS m WHERE m.tenant_id = r.tenant_id AND m.group_id = r.id AND ",
        {"value": ("m.principal_id", EXACT), "type": ("'User'::text", STRING)},
    ),
}
_TOKEN = re.compile(r'\s*("(?:[^"\\\x00-\x1f]|\\.)*"|[\[\]()]|[A-Za-z0-9:.$_-]+)')
_STRING_OPS = {"co": "strpos({column}, %s) > 0", "sw": "starts_with({column}, %s)", "ew": "starts_with(reverse({column}), reverse(%s))"}
_COMPARISONS = {"eq": "=", "ne": "<>", "gt": ">", "ge": ">=", "lt": "<", "le": "<="}


class FilterParser:
    def __init__(self, source: str, schema: str):
        self.schema = schema
        self.tokens = []
        self.index = 0
        self.parameters = []
        remaining = source.strip()
        if len(remaining) > 2048:
            self.fail()
        while remaining:
            match = _TOKEN.match(remaining)
            if not match or len(self.tokens) >= 128:
                self.fail()
            self.tokens.append(match[1])
            remaining = remaining[match.end():]

    @staticmethod
    def fail():
        raise ScimError(400, "The filter contains an unsupported attribute, operator, or value", "invalidFilter")

    def peek(self):
        return self.tokens[self.index].lower() if self.index < len(self.tokens) else None

    def take(self, expected: str | None = None):
        if self.index >= len(self.tokens) or (expected is not None and self.peek() != expected):
            self.fail()
        value = self.tokens[self.index]
        self.index += 1
        return value

    def compile(self, fields: dict, values: dict) -> tuple[str, tuple]:
        result = self.expression(fields, values, 0)
        if self.peek() is not None:
            self.fail()
        return result, tuple(self.parameters)

    def expression(self, fields: dict, values: dict, depth: int, *, conjunction: bool = False) -> str:
        if depth > 12:
            self.fail()
        if conjunction:
            parts = [self.term(fields, values, depth)]
            operator = "and"
        else:
            parts = [self.expression(fields, values, depth + 1, conjunction=True)]
            operator = "or"
        while self.peek() == operator:
            self.take()
            parts.append(
                self.term(fields, values, depth) if conjunction
                else self.expression(fields, values, depth + 1, conjunction=True)
            )
        return "(" + f" {operator.upper()} ".join(parts) + ")"

    def term(self, fields: dict, values: dict, depth: int) -> str:
        negated = self.peek() == "not"
        if negated:
            self.take()
        if negated or self.peek() == "(":
            self.take("(")
            result = self.expression(fields, values, depth + 1)
            self.take(")")
            return f"NOT COALESCE({result}, FALSE)" if negated else result

        name = unqualify(self.take(), self.schema)
        if name in values:
            prefix, nested = values[name]
            if self.peek() == "pr":
                self.take()
                return f"EXISTS ({prefix}TRUE)"
            self.take("[")
            predicate = self.expression(nested, {}, depth + 1)
            self.take("]")
            return f"EXISTS ({prefix}{predicate})"
        parent, _, child = name.partition(".")
        if parent in values:
            prefix, nested = values[parent]
            return f"EXISTS ({prefix}{self.comparison(nested.get(child))})"
        return self.comparison(fields.get(name))

    def comparison(self, field: tuple[str, str] | None) -> str:
        if field is None:
            self.fail()
        column, kind = field
        op = self.take().lower()
        if op == "pr":
            return f"{column} IS NOT NULL"
        if op not in _COMPARISONS and (op not in _STRING_OPS or kind not in (STRING, EXACT)):
            self.fail()
        token = self.take()
        if kind == BOOLEAN:
            if token.lower() not in ("true", "false") or op not in ("eq", "ne"):
                self.fail()
            value = token.lower() == "true"
        else:
            if not token.startswith('"'):
                self.fail()
            try:
                value = json.loads(token)
                # Validate before sending the value to PostgreSQL.
                value.encode("utf-8")
                if "\x00" in value:
                    self.fail()
                if kind == DATE:
                    value = datetime.fromisoformat(value)
                    if value.tzinfo is None:
                        self.fail()
            except (ValueError, UnicodeError):
                self.fail()
        self.parameters.append(value)
        parameter = "%s"
        if kind == STRING:
            column, parameter = f"lower({column})", "lower(%s)"
        if op in _STRING_OPS:
            return _STRING_OPS[op].format(column=column).replace("%s", parameter)
        return f"{column} {_COMPARISONS[op]} {parameter}"


def filter_query(schema: str, text: str | None, order: str | None, direction: str | None):
    fields, values = (USER_FIELDS, USER_VALUES) if schema == USER else (GROUP_FIELDS, GROUP_VALUES)
    predicate, parameters = FilterParser(text, schema).compile(fields, values) if text is not None else ("TRUE", ())
    column = "r.id"
    if order:
        field = fields.get(unqualify(order, schema))
        if field is None:
            raise ScimError(400, "Unsupported sort attribute", "invalidValue")
        value, kind = field
        column = f"lower({value})" if kind == STRING else value
    direction = (direction or "ascending").lower()
    if direction not in {"ascending", "descending"}:
        raise ScimError(400, "Unsupported sort order", "invalidValue")
    keyword = "DESC" if direction == "descending" else "ASC"
    return predicate, parameters, f"{column} {keyword} NULLS LAST, r.id"
