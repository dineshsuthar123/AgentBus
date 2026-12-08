"""Project Stripe sandbox refund and cancellation facts without changing access or moving money."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import hashlib
import hmac
import os
from pathlib import Path
import re
import time
from typing import Annotated, Literal

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from .audit import append_event, digest_json, lock_organization
from .auth import Principal, require_principal, validate_current
from .db import TENANT_PATTERN
from .gateway.wire import parse_json


_REFUND_EVENTS = frozenset({"refund.created", "refund.updated", "refund.failed"})
_CANCELLATION = "customer.subscription.deleted"
_TERMINAL_REFUNDS = frozenset({"succeeded", "failed", "canceled"})
_REPLAY_SECONDS = 300
_MAX_BODY_BYTES = 128 * 1024
_MAX_DESTINATIONS = 100
_SLUG = r"^[a-z0-9][a-z0-9_-]{0,63}$"
_VERSION = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}(?:\.[a-z]+)?$"
_ENV_NAME = r"^[A-Z][A-Z0-9_]{0,127}$"
RefundState = Literal["pending", "requires_action", "succeeded", "failed", "canceled"]
Disposition = Literal["applied", "ignored", "review_required"]
Actor = Annotated[Principal, Depends(require_principal)]
Portion = Annotated[int, Field(gt=0, le=2**53 - 1)]


class _DestinationInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    name: Annotated[str, Field(pattern=_SLUG)]
    tenant: Annotated[str, Field(pattern=f"^{TENANT_PATTERN}$")]
    api_version: Annotated[str, Field(pattern=_VERSION)]
    signing_secret_env: Annotated[str, Field(pattern=_ENV_NAME)]
    previous_signing_secret_env: Annotated[str, Field(pattern=_ENV_NAME)] | None = None


@dataclass(frozen=True)
class StripeDestination:
    name: str
    tenant: str
    api_version: str
    signing_secrets: tuple[bytes, ...] = field(repr=False)


StripeCatalog = dict[str, StripeDestination]


def load_stripe_sandbox_destinations(path: str | None, *, preview: bool) -> StripeCatalog:
    if path is None:
        return {}
    if not preview:
        raise ValueError("Stripe sandbox destinations require enterprise preview mode")
    with Path(path).open("rb") as stream:
        raw = stream.read(_MAX_BODY_BYTES + 1)
    if len(raw) > _MAX_BODY_BYTES:
        raise ValueError("Stripe sandbox destination catalog is too large")
    rows = parse_json(raw)
    if not isinstance(rows, list) or len(rows) > _MAX_DESTINATIONS:
        raise ValueError("Stripe sandbox destination catalog requires up to 100 entries")

    catalog: StripeCatalog = {}
    tenants = set()
    assigned_keys = set()
    for row in rows:
        try:
            form = _DestinationInput.model_validate(row)
        except ValueError:
            raise ValueError("Invalid Stripe sandbox destination configuration") from None
        names = [form.signing_secret_env]
        if form.previous_signing_secret_env is not None:
            names.append(form.previous_signing_secret_env)
        secrets = tuple(os.getenv(name, "") for name in names)
        if any(re.fullmatch(r"whsec_[A-Za-z0-9_-]{16,256}", secret) is None for secret in secrets):
            raise ValueError("A configured Stripe webhook signing secret is unavailable")
        fingerprints = {hashlib.sha256(value.encode("ascii")).digest() for value in secrets}
        if (form.name in catalog or form.tenant in tenants
                or len(fingerprints) != len(secrets) or assigned_keys & fingerprints):
            raise ValueError("Duplicate Stripe sandbox destination, tenant, or signing key")
        catalog[form.name] = StripeDestination(form.name, form.tenant, form.api_version,
                                               tuple(value.encode("ascii") for value in secrets))
        tenants.add(form.tenant)
        assigned_keys.update(fingerprints)
    return catalog


def verify_stripe_signature(body: bytes, signature: str, secrets: tuple[bytes, ...], *, now: int) -> bool:
    """Verify the signed delivery timestamp and exact received body under the active keys."""
    if not 0 < len(signature) <= 2048 or not signature.isascii():
        return False
    parts = [entry.strip().partition("=") for entry in signature.split(",")]
    timestamps = [value for key, separator, value in parts if key == "t" and separator]
    candidates = [value for key, separator, value in parts if key == "v1" and separator]
    if (len(timestamps) != 1 or not re.fullmatch(r"[0-9]{1,12}", timestamps[0])
            or not 1 <= len(candidates) <= 8
            or any(re.fullmatch(r"[a-f0-9]{64}", candidate) is None for candidate in candidates)
            or abs(now - int(timestamps[0])) > _REPLAY_SECONDS):
        return False
    signed = timestamps[0].encode("ascii") + b"." + body
    verified = False
    for secret in secrets:
        expected = hmac.new(secret, signed, hashlib.sha256).hexdigest()
        for candidate in candidates:
            verified |= hmac.compare_digest(expected, candidate)
    return verified


class _StripeObject(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")


class _Snapshot(_StripeObject):
    object: dict


class _Event(_StripeObject):
    id: Annotated[str, Field(pattern=r"^evt_[A-Za-z0-9]{1,96}$")]
    object: Literal["event"]
    type: Annotated[str, Field(min_length=1, max_length=96)]
    api_version: Annotated[str, Field(pattern=_VERSION)]
    created: Portion
    livemode: bool
    account: None = None
    context: None = None
    data: _Snapshot


class _Refund(_StripeObject):
    id: Annotated[str, Field(pattern=r"^re_[A-Za-z0-9]{1,96}$")]
    object: Literal["refund"]
    payment_intent: Annotated[str, Field(pattern=r"^pi_[A-Za-z0-9]{1,96}$")]
    amount: Portion
    currency: Literal["usd"]
    status: RefundState


class _Cancellation(_StripeObject):
    id: Annotated[str, Field(pattern=r"^sub_[A-Za-z0-9]{1,96}$")]
    object: Literal["subscription"]
    customer: Annotated[str, Field(pattern=r"^cus_[A-Za-z0-9]{1,96}$")]
    status: Literal["canceled"]
    ended_at: Portion


class WebhookReceipt(BaseModel):
    disposition: Disposition
    duplicate: bool


class RefundView(BaseModel):
    refund_id: str
    amount_minor: int
    status: RefundState
    event_created_at: int


class SandboxInvoiceView(BaseModel):
    invoice_month: date
    payment_intent_id: str
    amount_minor: int
    currency: Literal["USD"]
    refunded_minor: int
    review_required: bool
    refunds: list[RefundView]
    next_after: str | None


class SandboxSubscriptionView(BaseModel):
    subscription_id: str
    ended_at: int | None
    status: Literal["bound", "cancelled"]
    review_required: bool


@dataclass(frozen=True)
class _Change:
    disposition: Disposition
    reason: str


def _apply_refund(conn, profile: StripeDestination, event: _Event, refund: _Refund) -> _Change:
    tenant, destination = profile.tenant, profile.name
    invoice = conn.execute(
        """
        SELECT i.amount_minor,i.status FROM stripe_sandbox_payment_bindings b
        JOIN enterprise_invoices i ON (i.tenant_id, i.month) = (b.tenant_id, b.invoice_month)
        WHERE b.tenant_id = %s AND b.destination = %s AND b.payment_intent_id = %s
        """,
        (tenant, destination, refund.payment_intent),
    ).fetchone()
    if invoice is None:
        raise HTTPException(409, "The sandbox payment has no operator binding")
    if invoice["status"] not in ("open", "test_paid"):
        raise HTTPException(409, "The sandbox payment needs a finalized invoice")

    existing = conn.execute(
        """
        SELECT payment_intent_id,amount_minor,status,event_created_at FROM stripe_sandbox_refunds
        WHERE tenant_id = %s AND destination = %s AND refund_id = %s
        """,
        (tenant, destination, refund.id),
    ).fetchone()
    if existing is not None:
        if (existing["payment_intent_id"], existing["amount_minor"]) != (refund.payment_intent, refund.amount):
            return _Change("review_required", "refund_identity_changed")
        if existing["status"] in _TERMINAL_REFUNDS:
            if refund.status in _TERMINAL_REFUNDS and existing["status"] != refund.status:
                return _Change("review_required", "conflicting_terminal_refund")
            return _Change("ignored", "refund_already_terminal")
        if event.created < existing["event_created_at"]:
            return _Change("ignored", "older_refund_snapshot")
        if event.created == existing["event_created_at"] and refund.status not in _TERMINAL_REFUNDS:
            return _Change("ignored", "same_second_nonterminal_refund")

    # An existing nonterminal refund contributes no succeeded balance. The tenant lock keeps
    # the cap correct across different refund IDs and webhook replicas.
    if refund.amount > invoice["amount_minor"]:
        return _Change("review_required", "refund_exceeds_invoice")
    if refund.status == "succeeded":
        consumed = conn.execute(
            """
            SELECT COALESCE(sum(amount_minor), 0) AS succeeded FROM stripe_sandbox_refunds
            WHERE tenant_id = %s AND destination = %s AND payment_intent_id = %s AND status = 'succeeded'
            """,
            (tenant, destination, refund.payment_intent),
        ).fetchone()["succeeded"]
        if consumed + refund.amount > invoice["amount_minor"]:
            return _Change("review_required", "refund_total_exceeds_invoice")

    conn.execute(
        """
        INSERT INTO stripe_sandbox_refunds
            (tenant_id,destination,refund_id,payment_intent_id,amount_minor,status,event_created_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (tenant_id,destination,refund_id) DO UPDATE
            SET status = excluded.status,event_created_at = excluded.event_created_at
        """,
        (tenant, destination, refund.id, refund.payment_intent, refund.amount, refund.status, event.created),
    )
    if existing is not None and existing["status"] == refund.status:
        return _Change("ignored", "refund_status_unchanged")
    return _Change("applied", "refund_status_recorded")


def _apply_cancellation(conn, profile: StripeDestination, cancellation: _Cancellation) -> _Change:
    binding = conn.execute(
        """
        SELECT customer_id FROM stripe_sandbox_subscription_bindings
        WHERE tenant_id = %s AND destination = %s AND subscription_id = %s
        """,
        (profile.tenant, profile.name, cancellation.id),
    ).fetchone()
    if binding is None or binding["customer_id"] != cancellation.customer:
        raise HTTPException(409, "The sandbox subscription has no matching operator binding")
    identity = (profile.tenant, profile.name, cancellation.id)
    inserted = conn.execute(
        """
        INSERT INTO stripe_sandbox_cancellations (tenant_id,destination,subscription_id,ended_at)
        VALUES (%s,%s,%s,%s)
        ON CONFLICT (tenant_id,destination,subscription_id) DO NOTHING
        RETURNING ended_at
        """,
        (*identity, cancellation.ended_at),
    ).fetchone()
    if inserted is not None:
        return _Change("applied", "sandbox_cancellation_recorded")
    existing = conn.execute(
        "SELECT ended_at FROM stripe_sandbox_cancellations WHERE tenant_id = %s AND destination = %s AND subscription_id = %s",
        identity,
    ).fetchone()
    if existing["ended_at"] != cancellation.ended_at:
        return _Change("review_required", "conflicting_cancellation_end")
    return _Change("ignored", "sandbox_subscription_already_cancelled")


def _consume(db, profile: StripeDestination, event: _Event, item: _Refund | _Cancellation) -> dict:
    tenant, destination = profile.tenant, profile.name
    digest = digest_json([event.type, event.api_version, event.created, item.model_dump()])
    resource_id = item.payment_intent if isinstance(item, _Refund) else item.id
    with db.transaction(tenant) as conn:
        organization = lock_organization(conn, tenant)
        if organization is None or not organization["enabled"]:
            raise HTTPException(404, "Stripe sandbox destination is unavailable")
        prior = conn.execute(
            """
            SELECT event_digest,disposition FROM stripe_sandbox_webhook_receipts
            WHERE tenant_id = %s AND destination = %s AND event_id = %s
            """,
            (tenant, destination, event.id),
        ).fetchone()
        if prior is not None:
            if prior["event_digest"] != digest:
                raise HTTPException(409, "This Stripe event ID is bound to different content")
            return {"disposition": prior["disposition"], "duplicate": True}

        change = (_apply_refund(conn, profile, event, item) if isinstance(item, _Refund)
                  else _apply_cancellation(conn, profile, item))
        conn.execute(
            """
            INSERT INTO stripe_sandbox_webhook_receipts
                (tenant_id,destination,event_id,event_type,event_digest,resource_id,disposition,reason)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (tenant, destination, event.id, event.type, digest, resource_id, change.disposition, change.reason),
        )
        if change.disposition != "ignored":
            append_event(conn, tenant, "stripe-sandbox", "billing.stripe_sandbox." + change.disposition, event.id, {
                "type": event.type, "resource_id": resource_id, "reason": change.reason,
            })
        return {"disposition": change.disposition, "duplicate": False}


def _parse_event(
    body: bytes, profile: StripeDestination, *, now: int,
) -> tuple[_Event, _Refund | _Cancellation | None]:
    try:
        event = _Event.model_validate(parse_json(body))
        if event.livemode or event.created > now + _REPLAY_SECONDS:
            raise ValueError("Unexpected snapshot mode or creation time")
        if event.api_version != profile.api_version:
            raise ValueError("Unexpected snapshot API version")
        if event.type in _REFUND_EVENTS:
            refund = _Refund.model_validate(event.data.object)
            if event.type == "refund.failed" and refund.status != "failed":
                raise ValueError("Unexpected refund status for failure event")
            return event, refund
        if event.type == _CANCELLATION:
            cancellation = _Cancellation.model_validate(event.data.object)
            if cancellation.ended_at > event.created:
                raise ValueError("Cancellation ended after the snapshot was created")
            return event, cancellation
        return event, None
    except (ValueError, RecursionError):
        raise HTTPException(400, "Unsupported Stripe sandbox snapshot") from None


async def _read_webhook_body(request: Request) -> bytes:
    raw = bytearray()
    with anyio.move_on_after(5) as deadline:
        async for chunk in request.stream():
            if len(raw) + len(chunk) > _MAX_BODY_BYTES:
                raise HTTPException(413, "Stripe webhook body is too large")
            raw.extend(chunk)
    if deadline.cancel_called:
        raise HTTPException(408, "Stripe webhook body deadline exceeded")
    return bytes(raw)


def _profile_for_actor(catalog: StripeCatalog, actor: Principal, request: Request) -> StripeDestination:
    actor.require("owner", "admin", "auditor")
    profile = next((candidate for candidate in catalog.values() if candidate.tenant == actor.tenant_id), None)
    if profile is None or not request.app.state.settings.preview:
        raise HTTPException(404, "Stripe sandbox is unavailable for this organization")
    return profile


def create_stripe_sandbox_router(catalog: StripeCatalog) -> APIRouter:
    router = APIRouter(prefix="/v1/billing/stripe-sandbox", tags=["Stripe sandbox"])

    @router.post("/webhooks/{destination}", response_model=WebhookReceipt)
    async def stripe_sandbox_webhook(destination: str, request: Request):
        profile = catalog.get(destination)
        if profile is None or not request.app.state.settings.preview:
            raise HTTPException(404, "Stripe sandbox destination is unavailable")
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise HTTPException(415, "Stripe webhook requires JSON")
        signatures = request.headers.getlist("stripe-signature")
        if len(signatures) != 1:
            raise HTTPException(400, "Invalid Stripe webhook signature")
        body = await _read_webhook_body(request)
        now = int(time.time())
        if not verify_stripe_signature(body, signatures[0], profile.signing_secrets, now=now):
            raise HTTPException(400, "Invalid Stripe webhook signature")
        event, item = _parse_event(body, profile, now=now)
        if item is None:
            return {"disposition": "ignored", "duplicate": False}
        return await anyio.to_thread.run_sync(_consume, request.app.state.db, profile, event, item)

    @router.get("/invoices/{month}", response_model=SandboxInvoiceView)
    def stripe_sandbox_invoice(
        month: date, request: Request, actor: Actor,
        limit: Annotated[int, Query(ge=1, le=100)] = 25,
        after: Annotated[str | None, Query(pattern=r"^re_[A-Za-z0-9]{1,96}$")] = None,
    ):
        profile = _profile_for_actor(catalog, actor, request)
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            validate_current(conn, actor)
            identity = (actor.tenant_id, profile.name)
            bound = conn.execute(
                """
                SELECT b.invoice_month,b.payment_intent_id,i.amount_minor,
                    COALESCE((SELECT sum(amount_minor) FROM stripe_sandbox_refunds r
                        WHERE (r.tenant_id,r.destination,r.payment_intent_id) =
                              (b.tenant_id,b.destination,b.payment_intent_id)
                          AND r.status = 'succeeded'),0)::bigint AS refunded_minor,
                    EXISTS (SELECT 1 FROM stripe_sandbox_webhook_receipts e
                        WHERE (e.tenant_id,e.destination,e.resource_id) =
                              (b.tenant_id,b.destination,b.payment_intent_id)
                          AND e.disposition = 'review_required') AS review_required,
                    (SELECT COALESCE(jsonb_agg(page ORDER BY refund_id),'[]'::jsonb) FROM (
                        SELECT refund_id,amount_minor,status,event_created_at FROM stripe_sandbox_refunds r
                        WHERE (r.tenant_id,r.destination,r.payment_intent_id) =
                              (b.tenant_id,b.destination,b.payment_intent_id)
                          AND (%s::text IS NULL OR r.refund_id > %s)
                        ORDER BY refund_id LIMIT %s
                    ) page) AS refund_page
                FROM stripe_sandbox_payment_bindings b
                JOIN enterprise_invoices i ON (i.tenant_id, i.month) = (b.tenant_id, b.invoice_month)
                WHERE b.tenant_id = %s AND b.destination = %s AND b.invoice_month = %s
                """,
                (after, after, limit + 1, *identity, month),
            ).fetchone()
            if bound is None:
                raise HTTPException(404, "No Stripe sandbox payment binding for this invoice")
            rows = bound.pop("refund_page")
            return {**bound, "currency": "USD", "refunds": rows[:limit],
                    "next_after": rows[limit - 1]["refund_id"] if len(rows) > limit else None}

    @router.get("/subscription", response_model=SandboxSubscriptionView)
    def stripe_sandbox_subscription(request: Request, actor: Actor):
        profile = _profile_for_actor(catalog, actor, request)
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            validate_current(conn, actor)
            identity = (actor.tenant_id, profile.name)
            row = conn.execute(
                """
                SELECT b.subscription_id,c.ended_at,
                    EXISTS(SELECT 1 FROM stripe_sandbox_webhook_receipts e
                        WHERE (e.tenant_id,e.destination,e.resource_id) =
                              (b.tenant_id,b.destination,b.subscription_id)
                          AND e.disposition = 'review_required') AS review_required
                FROM stripe_sandbox_subscription_bindings b
                LEFT JOIN stripe_sandbox_cancellations c USING (tenant_id,destination,subscription_id)
                WHERE b.tenant_id = %s AND b.destination = %s
                """,
                identity,
            ).fetchone()
            if row is None:
                raise HTTPException(404, "No Stripe sandbox subscription binding")
            return {**row, "status": "cancelled" if row["ended_at"] else "bound"}

    return router
