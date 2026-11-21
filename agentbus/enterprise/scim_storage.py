from __future__ import annotations

import re
from uuid import uuid4

from psycopg.types.json import Jsonb
from pydantic import ValidationError

from .audit import append_event
from .scim_protocol import (
    EXACT, GROUP, MAX_MEMBERS, STRING, USER, FilterParser,
    GroupInput, Member, PatchInput, ScimError, ScimName, ScimValue, UserInput,
)

TABLES = {USER: "principals", GROUP: "scim_groups"}
LINKS = {
    USER: """
        ARRAY(SELECT m.group_id FROM scim_group_members AS m
              WHERE m.tenant_id = r.tenant_id AND m.principal_id = r.id ORDER BY m.group_id)
    """,
    GROUP: """
        ARRAY(SELECT m.principal_id FROM scim_group_members AS m
              WHERE m.tenant_id = r.tenant_id AND m.group_id = r.id ORDER BY m.principal_id)
    """,
}
USER_FILTER = "r.scim_user_name IS NOT NULL AND r.scim_deleted_at IS NULL"


def read_resource(conn, schema: str, resource_id: str) -> dict:
    condition = " AND " + USER_FILTER if schema == USER else ""
    row = conn.execute(
        f"SELECT r.*, {LINKS[schema]} AS links FROM {TABLES[schema]} AS r WHERE r.id = %s{condition}",
        (resource_id,),
    ).fetchone()
    if row is None:
        raise ScimError(404, "SCIM resource not found")
    return row


def list_resources(conn, schema: str, predicate: str, args: tuple, order: str, start: int, count: int):
    where = f"({predicate})"
    if schema == USER:
        where += " AND " + USER_FILTER
    table = TABLES[schema]
    total = conn.execute(f"SELECT count(*) AS total FROM {table} AS r WHERE {where}", args).fetchone()["total"]
    rows = conn.execute(
        f"SELECT r.*, {LINKS[schema]} AS links FROM {table} AS r WHERE {where} ORDER BY {order} LIMIT %s OFFSET %s",
        (*args, count, start - 1),
    ).fetchall() if count else []
    return total, rows


def _profile(form: UserInput) -> dict:
    return form.model_dump(exclude={"schemas", "userName", "externalId", "active"}, exclude_none=True)


def _validate_name(conn, form: UserInput, resource_id: str) -> None:
    match = conn.execute(
        """
        SELECT id FROM principals
        WHERE lower(scim_user_name) = lower(%s) AND scim_user_name IS NOT NULL AND scim_deleted_at IS NULL
          AND id <> %s LIMIT 1
        """, (form.userName, resource_id),
    ).fetchone()
    if match:
        raise ScimError(409, "The userName is already in use", "uniqueness")


def create_resource(conn, tenant_id: str, who: str, form: UserInput | GroupInput):
    if isinstance(form, UserInput):
        schema = USER
        resource_id = f"scim-{uuid4().hex}"
        _validate_name(conn, form, resource_id)
        conn.execute(
            """
            INSERT INTO principals (tenant_id,id,role,enabled,scim_user_name,scim_external_id,scim_profile)
            VALUES (%s,%s,'viewer',%s,%s,%s,%s)
            """, (tenant_id, resource_id, form.active is not False, form.userName, form.externalId, Jsonb(_profile(form))),
        )
        kind = "identity.scim_provisioned"
    else:
        schema = GROUP
        resource_id = f"group-{uuid4().hex}"
        members = {member.value for member in form.members}
        validate_members(conn, members)
        conn.execute(
            "INSERT INTO scim_groups (tenant_id,id,display_name,external_id) VALUES (%s,%s,%s,%s)",
            (tenant_id, resource_id, form.displayName, form.externalId),
        )
        change_members(conn, tenant_id, resource_id, set(), members)
        kind = "identity.scim_group_created"
    append_event(conn, tenant_id, who, kind, resource_id, {})
    return read_resource(conn, schema, resource_id)


def validate_members(conn, members: set[str]):
    if not members:
        return
    matches = conn.execute(
        f"SELECT r.id FROM principals AS r WHERE r.id = ANY(%s) AND {USER_FILTER}",
        (sorted(members),),
    ).fetchall()
    if {row["id"] for row in matches} != members:
        raise ScimError(400, "A group member is not a provisioned user in this organization", "invalidValue")


def _touch_users(conn, ids: set[str]):
    if ids:
        conn.execute(
            "UPDATE principals SET scim_revision = scim_revision + 1, scim_updated_at = clock_timestamp() "
            "WHERE id = ANY(%s)", (sorted(ids),),
        )


def change_members(conn, tenant_id: str, group_id: str, previous: set[str], members: set[str]):
    removed = sorted(previous - members)
    added = sorted(members - previous)
    if removed:
        conn.execute("DELETE FROM scim_group_members WHERE group_id = %s AND principal_id = ANY(%s)", (group_id, removed))
    if added:
        at_limit = conn.execute(
            """
            SELECT principal_id FROM scim_group_members WHERE principal_id = ANY(%s)
            GROUP BY principal_id HAVING count(*) >= %s LIMIT 1
            """, (added, MAX_MEMBERS),
        ).fetchone()
        if at_limit:
            raise ScimError(400, "The group membership limit was reached for a user", "invalidValue")
        conn.execute(
            "INSERT INTO scim_group_members (tenant_id,group_id,principal_id) SELECT %s,%s,unnest(%s::text[])",
            (tenant_id, group_id, added),
        )
    _touch_users(conn, previous.symmetric_difference(members))


def revoke_user_credentials(conn, principal_id: str):
    for table in ("credentials", "scim_credentials"):
        conn.execute(
            f"UPDATE {table} SET revoked_at = clock_timestamp() WHERE principal_id = %s AND revoked_at IS NULL",
            (principal_id,),
        )


def update_resource(conn, tenant_id: str, who: str, row: dict, form: UserInput | GroupInput):
    resource_id = row["id"]
    if isinstance(form, UserInput):
        if row["role"] == "owner":
            raise ScimError(403, "SCIM cannot manage an organization owner")
        _validate_name(conn, form, resource_id)
        profile = _profile(form)
        active = row["enabled"] if form.active is None else form.active
        if (form.userName, form.externalId, active, profile) == (
            row["scim_user_name"], row["scim_external_id"], row["enabled"], row["scim_profile"],
        ):
            return row
        conn.execute(
            "UPDATE principals SET scim_user_name = %s, scim_external_id = %s, enabled = %s, scim_profile = %s WHERE id = %s",
            (form.userName, form.externalId, active, Jsonb(profile), resource_id),
        )
        if not active:
            revoke_user_credentials(conn, resource_id)
        schema, kind = USER, "identity.scim_user_updated"
        detail = {"active": active}
    else:
        previous = set(row["links"])
        members = {member.value for member in form.members}
        if (form.displayName, form.externalId, members) == (row["display_name"], row["external_id"], previous):
            return row
        validate_members(conn, members)
        conn.execute(
            """
            UPDATE scim_groups
            SET display_name = %s, external_id = %s, revision = revision + 1, updated_at = clock_timestamp()
            WHERE id = %s
            """,
            (form.displayName, form.externalId, resource_id),
        )
        change_members(conn, tenant_id, resource_id, previous, members)
        schema, kind = GROUP, "identity.scim_group_updated"
        detail = {"member_count": len(members)}
    append_event(conn, tenant_id, who, kind, resource_id, detail)
    return read_resource(conn, schema, resource_id)


def delete_resource(conn, tenant_id: str, who: str, schema: str, row: dict):
    resource_id = row["id"]
    if schema == USER:
        if row["role"] == "owner":
            raise ScimError(403, "SCIM cannot manage an organization owner")
        conn.execute(
            """
            UPDATE principals SET enabled = FALSE, scim_deleted_at = clock_timestamp(),
            scim_user_name = NULL, scim_external_id = NULL, scim_profile = '{}'::jsonb WHERE id = %s
            """, (resource_id,),
        )
        revoke_user_credentials(conn, resource_id)
        conn.execute("DELETE FROM scim_group_members WHERE principal_id = %s", (resource_id,))
        if row["links"]:
            conn.execute(
                "UPDATE scim_groups SET revision = revision + 1, updated_at = clock_timestamp() WHERE id = ANY(%s)",
                (row["links"],),
            )
        kind = "identity.scim_deprovisioned"
    else:
        _touch_users(conn, set(row["links"]))
        conn.execute("DELETE FROM scim_groups WHERE id = %s", (resource_id,))
        kind = "identity.scim_group_deleted"
    append_event(conn, tenant_id, who, kind, resource_id, {})


def _stored_input(schema: str, row: dict) -> dict:
    common = {"schemas": [schema]}
    if schema == USER:
        return {
            **common, **row["scim_profile"], "userName": row["scim_user_name"], "active": row["enabled"],
            "externalId": row["scim_external_id"],
        }
    return {
        **common, "displayName": row["display_name"], "externalId": row["external_id"],
        "members": [{"value": member, "type": "User"} for member in row["links"]],
    }


_FILTERED_PATH = re.compile(r"^([^.[\]]+)\[(.+)\](?:\.([^.[\]]+))?$")
_MULTI = {"emails", "phoneNumbers", "members"}


def _canonical(field: str, dictionary) -> str:
    for name in dictionary:
        if name.lower() == field:
            return name
    raise ScimError(400, "Unsupported attribute path", "invalidPath")


def _matches(conn, items: list[dict], rule: str, schema: str, attribute: str) -> set[int]:
    if attribute == "members":
        fields = {"value": ("m.item->>'value'", EXACT), "type": ("m.item->>'type'", STRING)}
    else:
        fields = {field.lower(): (f"m.item->>'{field}'", STRING) for field in ScimValue.model_fields}
        fields["primary"] = ("(m.item->>'primary')::boolean", "boolean")
    predicate, arguments = FilterParser(rule, schema).compile(fields, {})
    rows = conn.execute(
        f"SELECT m.idx FROM jsonb_array_elements(%s) WITH ORDINALITY AS m(item,idx) WHERE {predicate}",
        (Jsonb(items), *arguments),
    ).fetchall()
    return {item["idx"] - 1 for item in rows}


def _member_values(field: str, value) -> list[dict]:
    if value is None:
        return []
    values = value if isinstance(value, list) else [value]
    limit, model = (MAX_MEMBERS, Member) if field == "members" else (25, ScimValue)
    if len(values) > limit:
        raise ScimError(400, "A multi-valued attribute exceeded its limit", "invalidValue")
    return [model.model_validate(value).model_dump(exclude_none=True) for value in values]


def _merge_entries(field: str, before: list[dict], added: list[dict]) -> list[dict]:
    if field == "members":
        return list({entry["value"]: entry for entry in before + added}.values())
    if any(item.get("primary") for item in added):
        before = [{**item, "primary": False} if item.get("primary") else item for item in before]
    return before + [item for item in added if item not in before]


def _edit_list(conn, source: dict, schema: str, field: str, matched: re.Match | None, op: str, value):
    items = source.get(field) or []
    if not matched:
        if op == "remove":
            source.pop(field, None)
        elif op == "replace":
            source[field] = _member_values(field, value)
        else:
            source[field] = _merge_entries(field, items, _member_values(field, value))
        return
    indexes = _matches(conn, items, matched[2], schema, field)
    if op == "replace" and not indexes:
        raise ScimError(400, "The selected array value was not found", "noTarget")
    if op == "add" and not indexes:
        raise ScimError(400, "The selected array value was not found", "noTarget")
    child = matched[3]
    if child:
        if field == "members":
            raise ScimError(400, "Group member sub-attributes are immutable", "mutability")
        child = _canonical(child.lower(), ScimValue.model_fields)
        for index, item in enumerate(items):
            if index in indexes:
                if op == "remove":
                    item.pop(child, None)
                else:
                    item[child] = value
            elif child == "primary" and value is True and item.get("primary"):
                item["primary"] = False
        return
    kept = [item for index, item in enumerate(items) if index not in indexes]
    if op == "remove":
        source[field] = kept
    elif op == "replace":
        source[field] = _merge_entries(field, kept, _member_values(field, value))
    else:
        source[field] = _merge_entries(field, items, _member_values(field, value))


def _apply_change(conn, source: dict, schema: str, model, path: str, op: str, value) -> None:
    # An attribute path can be fully qualified. Only the attribute names are case-insensitive.
    prefix = schema + ":"
    if path.lower().startswith(prefix.lower()):
        path = path[len(prefix):]
    match = _FILTERED_PATH.fullmatch(path)
    parent, _, child = path.partition(".") if match is None else (match[1], "", "")
    lowered = parent.lower()
    if lowered in model.readonly or lowered == "schemas":
        raise ScimError(400, "The selected attribute is read-only", "mutability")
    field = _canonical(lowered, model.model_fields)
    if field in _MULTI:
        if child:
            raise ScimError(400, "Select an array element before modifying sub-attributes", "invalidPath")
        _edit_list(conn, source, schema, field, match, op, value)
        return
    if child:
        if field != "name":
            raise ScimError(400, "Unsupported sub-attribute path", "invalidPath")
        part = _canonical(child.lower(), ScimName.model_fields)
        value = {part: value}
        if op == "remove":
            if source.get("name"):
                source["name"].pop(part, None)
            return
    if op == "remove":
        if field in ("userName", "displayName") and model.model_fields[field].is_required() or field == "active":
            raise ScimError(400, "The selected attribute cannot be removed", "mutability")
        source.pop(field, None)
    elif field == "name" and isinstance(value, dict):
        canonical_values = ScimName.model_validate(value).model_dump(exclude_unset=True)
        source[field] = {**(source.get(field) or {}), **canonical_values}
    else:
        source[field] = value


def apply_patch(conn, schema: str, row: dict, patch: PatchInput) -> UserInput | GroupInput:
    source = _stored_input(schema, row)
    model = UserInput if schema == USER else GroupInput
    for change in patch.Operations:
        op = change.op.lower()
        if op not in {"add", "remove", "replace"}:
            raise ScimError(400, "Unsupported PATCH operation", "invalidSyntax")
        if change.path is not None:
            targets = {change.path: change.value}
        elif op == "remove":
            raise ScimError(400, "A remove operation needs a path", "noTarget")
        elif isinstance(change.value, dict) and change.value:
            targets = change.value
        else:
            raise ScimError(400, "A pathless operation needs an attribute object", "invalidValue")
        try:
            for name, value in targets.items():
                _apply_change(conn, source, schema, model, name, op, value)
            validated = model.model_validate(source)
        except ValidationError:
            raise ScimError(400, "The requested change is invalid for this resource", "invalidValue") from None
        source = validated.model_dump(exclude_none=True)
    return validated
