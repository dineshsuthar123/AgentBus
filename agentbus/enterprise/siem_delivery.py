"""Deliver tenant audit events to collectors approved by the deployment operator."""
from __future__ import annotations

import asyncio
import ipaddress
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from .audit import append_event, digest_json, lock_organization
from .auth import Principal, require_principal, validate_current
from .db import Database, TENANT_PATTERN
from .evidence import siem_events
from .models import Identifier, Input

CONFIG_ENV = "SYNDRA_ENTERPRISE_SIEM_COLLECTORS_FILE"
MAX_ATTEMPTS = 5
LEASE_SECONDS = 30
SEND_SECONDS = 6
MAX_CONFIG_BYTES = 1_048_576
WRITE_ROLES = ("owner", "security_admin")
READ_ROLES = (*WRITE_ROLES, "auditor")
Actor = Annotated[Principal, Depends(require_principal)]
DeliveryState = Literal["pending", "sending", "delivered", "dead"]
AuditSequence = Annotated[int, Field(ge=1, le=2**63 - 1)]
PUBLIC_DELIVERY_FIELDS = """
    collector_id, sequence, state, attempts, due_at, last_attempt_at,
    last_status, last_error, finished_at
"""


class Collector(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    tenant_id: Annotated[str, Field(pattern=f"^{TENANT_PATTERN}$")]
    id: Identifier
    url: Annotated[str, Field(min_length=1, max_length=2048)]
    bearer_token_env: Annotated[str, Field(pattern=r"^SYNDRA_SIEM_TOKEN_[A-Z0-9_]{1,80}$")]
    allow_private: bool = False

    @property
    def digest(self) -> str:
        return digest_json(self.model_dump())

    def validate_url(self, preview: bool) -> None:
        error = "SIEM collectors require an approved literal-IP HTTPS URL"
        if re.search(r"[\s\x00-\x1f\x7f\\?#]", self.url):
            raise ValueError(error)
        try:
            parsed = urlsplit(self.url)
            address = ipaddress.ip_address(parsed.hostname or "")
            port = parsed.port
        except ValueError:
            raise ValueError(error) from None
        if (
            parsed.username is not None or parsed.password is not None or port == 0
            or address.is_link_local or address.is_multicast or address.is_unspecified
            or (address.is_reserved and not address.is_loopback)
            or (isinstance(address, ipaddress.IPv6Address) and (
                address.scope_id is not None or address.ipv4_mapped is not None
                or address.sixtofour is not None or address.teredo is not None or address.is_site_local
            ))
        ):
            raise ValueError(error)
        if not address.is_global and not (self.allow_private and address.is_private):
            raise ValueError("Private SIEM addresses require explicit approval")
        if parsed.scheme != "https" and not (parsed.scheme == "http" and preview and address.is_loopback):
            raise ValueError(error)


Collectors = dict[str, dict[str, Collector]]
CollectorFile = TypeAdapter(Annotated[list[Collector], Field(max_length=200)])


def load_siem_collectors(preview: bool = False) -> Collectors:
    path = os.getenv(CONFIG_ENV)
    if not path:
        return {}
    try:
        with Path(path).open("rb") as config:
            data = config.read(MAX_CONFIG_BYTES + 1)
    except OSError:
        raise ValueError("Unable to read the SIEM collector configuration") from None
    if len(data) > MAX_CONFIG_BYTES:
        raise ValueError("SIEM collector configuration exceeds the size limit")
    try:
        entries = CollectorFile.validate_json(data)
    except ValidationError:
        raise ValueError("Invalid SIEM collector configuration") from None
    result: Collectors = {}
    for collector in entries:
        collector.validate_url(preview)
        tenant_collectors = result.setdefault(collector.tenant_id, {})
        if collector.id in tenant_collectors or len(tenant_collectors) >= 8:
            raise ValueError("SIEM collector IDs must be unique per tenant with at most eight collectors")
        tenant_collectors[collector.id] = collector
    return result


class CollectorUpdate(Input):
    enabled: bool = Field(strict=True)


class CollectorStatus(BaseModel):
    id: str
    enabled: bool
    configuration: Literal["available", "missing", "changed"]
    updated_at: datetime | None = None


class CollectorPage(BaseModel):
    items: list[CollectorStatus]


class DeliveryStatus(BaseModel):
    collector_id: str
    sequence: int
    state: DeliveryState
    attempts: int
    due_at: datetime
    last_attempt_at: datetime | None
    last_status: int | None
    last_error: str | None
    finished_at: datetime | None


class DeliveryPage(BaseModel):
    items: list[DeliveryStatus]
    next_before_sequence: int | None


def _status(collector_id: str, configured: Collector | None, saved: dict | None) -> CollectorStatus:
    if configured is None:
        configuration = "missing"
    elif saved is not None and saved["config_digest"] != configured.digest:
        configuration = "changed"
    else:
        configuration = "available"
    return CollectorStatus(
        id=collector_id, enabled=saved["enabled"] if saved else False,
        configuration=configuration, updated_at=saved["updated_at"] if saved else None,
    )


def _saved_collector(conn, collector_id: str) -> dict | None:
    return conn.execute("SELECT * FROM siem_collectors WHERE id = %s", (collector_id,)).fetchone()


def create_siem_router(collectors: Collectors) -> APIRouter:
    router = APIRouter(prefix="/v1/security/siem", tags=["SIEM"])

    @router.get("/collectors", response_model=CollectorPage)
    def list_siem_collectors(request: Request, actor: Actor):
        actor.require(*READ_ROLES)
        configured = collectors.get(actor.tenant_id, {})
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            validate_current(conn, actor)
            saved = {row["id"]: row for row in conn.execute("SELECT * FROM siem_collectors").fetchall()}
        return {"items": [
            _status(collector_id, configured.get(collector_id), saved.get(collector_id))
            for collector_id in sorted(configured.keys() | saved.keys())
        ]}

    @router.put("/collectors/{collector_id}", response_model=CollectorStatus)
    def configure_siem_collector(collector_id: Identifier, form: CollectorUpdate, request: Request, actor: Actor):
        actor.require(*WRITE_ROLES)
        configured = collectors.get(actor.tenant_id, {}).get(collector_id)
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            saved = _saved_collector(conn, collector_id)
            if saved is None and configured is None:
                raise HTTPException(404, "SIEM collector not found")
            current = _status(collector_id, configured, saved)
            if form.enabled and (configured is None or current.configuration != "available"):
                raise HTTPException(409, "The deployment must approve this destination under a new collector ID")
            if current.enabled == form.enabled:
                return current
            if saved is None:
                saved = conn.execute(
                    """
                    INSERT INTO siem_collectors (tenant_id, id, config_digest, enabled)
                    VALUES (%s, %s, %s, true) RETURNING *
                    """,
                    (actor.tenant_id, collector_id, configured.digest),
                ).fetchone()
            else:
                saved = conn.execute(
                    """
                    UPDATE siem_collectors SET enabled = %s, updated_at = clock_timestamp()
                    WHERE id = %s RETURNING *
                    """,
                    (form.enabled, collector_id),
                ).fetchone()
            append_event(conn, actor.tenant_id, actor.id, "security.siem_collector.updated", collector_id,
                         {"enabled": form.enabled})
            return _status(collector_id, configured, saved)

    @router.get("/collectors/{collector_id}/deliveries", response_model=DeliveryPage)
    def list_siem_deliveries(
        collector_id: Identifier, request: Request, actor: Actor,
        state: DeliveryState | None = None,
        before_sequence: Annotated[int, Query(ge=1, le=2**63 - 1)] | None = None,
        limit: Annotated[int, Query(ge=1, le=250)] = 100,
    ):
        actor.require(*READ_ROLES)
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            validate_current(conn, actor)
            if collector_id not in collectors.get(actor.tenant_id, {}) and _saved_collector(conn, collector_id) is None:
                raise HTTPException(404, "SIEM collector not found")
            rows = conn.execute(
                f"""
                SELECT {PUBLIC_DELIVERY_FIELDS} FROM siem_deliveries
                WHERE collector_id = %s AND (%s::text IS NULL OR state = %s)
                  AND (%s::bigint IS NULL OR sequence < %s)
                ORDER BY sequence DESC LIMIT %s
                """,
                (collector_id, state, state, before_sequence, before_sequence, limit + 1),
            ).fetchall()
            next_before = rows[limit - 1]["sequence"] if len(rows) > limit else None
            return {"items": rows[:limit], "next_before_sequence": next_before}

    @router.post("/collectors/{collector_id}/deliveries/{sequence}/retry", response_model=DeliveryStatus)
    def retry_siem_delivery(collector_id: Identifier, sequence: AuditSequence, request: Request, actor: Actor):
        actor.require(*WRITE_ROLES)
        configured = collectors.get(actor.tenant_id, {}).get(collector_id)
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            saved = _saved_collector(conn, collector_id)
            if saved is None:
                raise HTTPException(404, "SIEM collector not found")
            if configured is None or configured.digest != saved["config_digest"] or not saved["enabled"]:
                raise HTTPException(409, "SIEM collector must be enabled with its approved configuration")
            row = conn.execute(
                f"""
                UPDATE siem_deliveries SET state = 'pending', attempts = 0, due_at = clock_timestamp(),
                    last_status = NULL, last_error = NULL, finished_at = NULL
                WHERE collector_id = %s AND sequence = %s AND state = 'dead'
                RETURNING {PUBLIC_DELIVERY_FIELDS}
                """,
                (collector_id, sequence),
            ).fetchone()
            if row is None:
                exists = conn.execute(
                    "SELECT 1 FROM siem_deliveries WHERE collector_id = %s AND sequence = %s",
                    (collector_id, sequence),
                ).fetchone()
                if exists is None:
                    raise HTTPException(404, "SIEM delivery not found")
                raise HTTPException(409, "Only dead-letter deliveries can be retried")
            append_event(conn, actor.tenant_id, actor.id, "security.siem_delivery.requeued", collector_id,
                         {"sequence": sequence})
            return row

    return router


class SiemDelivery:
    def __init__(self, database: Database, collectors: Collectors):
        self.database = database
        self.collectors = collectors

    def claim(self, tenant_id: str) -> dict | None:
        configured = self.collectors.get(tenant_id, {})
        if not configured:
            return None
        with self.database.transaction(tenant_id) as conn:
            conn.execute(
                """
                WITH expired AS (
                    SELECT collector_id, sequence FROM siem_deliveries
                    WHERE tenant_id = %s AND state = 'sending' AND lease_until <= statement_timestamp()
                      AND attempts >= %s
                    ORDER BY lease_until LIMIT 32 FOR UPDATE SKIP LOCKED
                )
                UPDATE siem_deliveries AS delivery
                SET state = 'dead', lease_token = NULL, lease_until = NULL,
                    last_error = 'lease_expired', last_status = NULL, finished_at = clock_timestamp()
                FROM expired WHERE delivery.tenant_id = %s
                  AND (delivery.collector_id, delivery.sequence) = (expired.collector_id, expired.sequence)
                """,
                (tenant_id, MAX_ATTEMPTS, tenant_id),
            )
            return conn.execute(
                """
                WITH candidate AS (
                    SELECT delivery.collector_id, delivery.sequence FROM siem_deliveries AS delivery
                    JOIN siem_collectors AS saved
                      ON (saved.tenant_id, saved.id) = (delivery.tenant_id, delivery.collector_id)
                    JOIN unnest(%s::text[], %s::text[]) AS reviewed(id, config_digest)
                      ON (reviewed.id, reviewed.config_digest) = (saved.id, saved.config_digest)
                    WHERE delivery.tenant_id = %s AND saved.enabled AND delivery.attempts < %s
                      AND ((delivery.state = 'pending' AND delivery.due_at <= statement_timestamp())
                        OR (delivery.state = 'sending' AND delivery.lease_until <= statement_timestamp()))
                    ORDER BY delivery.due_at, delivery.sequence, delivery.collector_id
                    LIMIT 1 FOR UPDATE OF delivery SKIP LOCKED
                )
                UPDATE siem_deliveries AS delivery
                SET state = 'sending', attempts = delivery.attempts + 1,
                    lease_token = %s, lease_until = clock_timestamp() + make_interval(secs => %s),
                    last_attempt_at = clock_timestamp()
                FROM candidate WHERE delivery.tenant_id = %s
                  AND (delivery.collector_id, delivery.sequence) = (candidate.collector_id, candidate.sequence)
                RETURNING delivery.*
                """,
                (list(configured), [item.digest for item in configured.values()], tenant_id, MAX_ATTEMPTS,
                 uuid4(), LEASE_SECONDS, tenant_id),
            ).fetchone()

    def finish(
        self, item: dict, state: Literal["pending", "delivered", "dead"],
        status: int | None, error: str | None = None, retry_seconds: int = 0,
    ) -> bool:
        with self.database.transaction(item["tenant_id"]) as conn:
            updated = conn.execute(
                """
                UPDATE siem_deliveries SET state = %s, lease_token = NULL, lease_until = NULL,
                    last_status = %s, last_error = %s,
                    due_at = CASE WHEN %s = 'pending' THEN clock_timestamp() + make_interval(secs => %s)
                        ELSE due_at END,
                    payload = CASE WHEN %s = 'delivered' THEN NULL ELSE payload END,
                    finished_at = CASE WHEN %s IN ('dead', 'delivered') THEN clock_timestamp() ELSE NULL END
                WHERE collector_id = %s AND sequence = %s AND state = 'sending'
                  AND lease_token = %s AND lease_until > clock_timestamp()
                """,
                (state, status, error, state, retry_seconds, state, state,
                 item["collector_id"], item["sequence"], item["lease_token"]),
            )
            return updated.rowcount == 1

    async def _send(self, collector: Collector, item: dict, token: str) -> tuple[int, int]:
        request_id = digest_json([item["tenant_id"], item["collector_id"], item["sequence"]])
        async with asyncio.timeout(SEND_SECONDS):
            async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
                async with client.stream(
                    "POST", collector.url, timeout=SEND_SECONDS,
                    headers={"Authorization": f"Bearer {token}", "Idempotency-Key": f"siem-{request_id}"},
                    json={"version": 1, "events": siem_events([item["payload"]])},
                ) as response:
                    retry_after = response.headers.get("Retry-After", "")
                    delay = min(300, int(retry_after)) if re.fullmatch(r"[0-9]{1,10}", retry_after) else 0
                    return response.status_code, delay

    def deliver_once(self, tenant_id: str) -> bool:
        item = self.claim(tenant_id)
        if item is None:
            return False
        collector = self.collectors[tenant_id][item["collector_id"]]
        token = os.getenv(collector.bearer_token_env, "")
        status, delay = None, 0
        error = "collector_token_unavailable"
        if re.fullmatch(r"[A-Za-z0-9._~+/=-]{1,4096}", token):
            error = "transport_error"
            try:
                status, delay = asyncio.run(self._send(collector, item, token))
            except (TimeoutError, httpx.TransportError):
                pass
            else:
                if 200 <= status < 300:
                    self.finish(item, "delivered", status)
                    return True
                error = "http_status"
        retryable = status is None or status in (408, 429) or status >= 500
        if retryable and item["attempts"] < MAX_ATTEMPTS:
            delay = max(delay, 5 * 2 ** (item["attempts"] - 1))
            self.finish(item, "pending", status, error, delay)
        else:
            self.finish(item, "dead", status, error)
        return True
