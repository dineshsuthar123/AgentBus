from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timezone
from typing import Any

from psycopg.types.json import Jsonb


def digest_json(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


def lock_organization(conn, tenant_id: str) -> dict | None:
    return conn.execute("SELECT * FROM organizations WHERE id = %s FOR UPDATE", (tenant_id,)).fetchone()


def _event_body(row: dict) -> dict:
    fields = ("tenant_id", "sequence", "actor_id", "kind", "target_id", "details", "previous_digest")
    return {**{key: row[key] for key in fields}, "created_at": row["created_at"].astimezone(timezone.utc).isoformat()}


def append_event(conn, tenant_id: str, actor_id: str, kind: str, target_id: str, details: dict) -> dict:
    organization = lock_organization(conn, tenant_id)
    event = {
        "tenant_id": tenant_id,
        "sequence": organization["audit_sequence"] + 1,
        "previous_digest": organization["audit_digest"],
        "actor_id": actor_id,
        "kind": kind,
        "target_id": target_id,
        "details": details,
        "created_at": datetime.now(timezone.utc),
    }
    event["digest"] = digest_json(_event_body(event))
    conn.execute(
        """
        INSERT INTO audit_events
          (tenant_id,sequence,actor_id,kind,target_id,details,created_at,digest,previous_digest)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """,
        (tenant_id, event["sequence"], actor_id, kind, target_id, Jsonb(details),
         event["created_at"], event["digest"], event["previous_digest"]),
    )
    conn.execute(
        "UPDATE organizations SET audit_sequence = %s, audit_digest = %s WHERE id = %s",
        (event["sequence"], event["digest"], tenant_id),
    )
    return event


def verify_events(events: list[dict], *, after: int, previous_digest: str) -> bool:
    for sequence, raw in enumerate(events, after + 1):
        event = dict(raw)
        if isinstance(event["created_at"], str):
            event["created_at"] = datetime.fromisoformat(event["created_at"])
        if (
            event["sequence"] != sequence
            or event["previous_digest"] != previous_digest
            or not hmac.compare_digest(digest_json(_event_body(event)), event["digest"])
        ):
            return False
        previous_digest = event["digest"]
    return True
