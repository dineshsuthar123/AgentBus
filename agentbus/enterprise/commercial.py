from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Literal, Protocol

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, StringConstraints

from .audit import append_event, digest_json, lock_organization
from .auth import Principal, require_principal, validate_current
from .models import Input

UTC_MONTH = "date_trunc('month', clock_timestamp() AT TIME ZONE 'UTC')::date"
INVOICE_FIELDS = (
    "month,status,currency,dispatches,unit_amount_minor,amount_minor,"
    "created_at,finalized_at,test_paid_at,voided_at,test_payment_id"
)
TEST_UNIT_AMOUNT_MINOR = 2
TEST_CURRENCY = "USD"
LOCAL_TEST_PROVIDER = "local-test"
Actor = Annotated[Principal, Depends(require_principal)]


class MonthlyUsage(BaseModel):
    month: date
    closed: bool
    dispatches: int


class Invoice(BaseModel):
    month: date
    status: Literal["draft", "open", "test_paid", "void"]
    currency: str
    dispatches: int
    unit_amount_minor: int
    amount_minor: int
    created_at: datetime
    finalized_at: datetime | None
    test_paid_at: datetime | None
    voided_at: datetime | None
    test_payment_id: str | None


class InvoicePage(BaseModel):
    items: list[Invoice]


class TestPaymentInput(Input):
    provider: Annotated[str, StringConstraints(min_length=1, max_length=40)]


class BillingProvider(Protocol):
    def payment_reference(
        self, tenant: str, month: date, amount_minor: int, currency: str, key_digest: str,
    ) -> str:
        """Return a stable payment reference for one exact invoice and idempotency key."""


class LocalTestBillingProvider:
    def payment_reference(
        self, tenant: str, month: date, amount_minor: int, currency: str, key_digest: str,
    ) -> str:
        return "test_" + digest_json([tenant, month.isoformat(), amount_minor, currency, key_digest])


def usage_month(conn, tenant: str, month: date) -> dict:
    if month.day != 1:
        raise HTTPException(422, "Use the first day of the UTC billing month")
    row = conn.execute(
        f"""
        SELECT {UTC_MONTH} AS current_month,coalesce(
            (SELECT dispatched FROM enterprise_dispatch_meter WHERE tenant_id = %s AND month = %s), 0
        ) AS dispatches
        """, (tenant, month),
    ).fetchone()
    if month > row["current_month"]:
        raise HTTPException(422, "The billing month is in the future")
    return {"month": month, "closed": month < row["current_month"], "dispatches": row["dispatches"]}


def _require_test_billing(request: Request) -> None:
    if not request.app.state.settings.preview:
        raise HTTPException(404, "Test billing is unavailable")


def _invoice(conn, tenant: str, month: date, *, required: bool = True) -> dict | None:
    row = conn.execute(
        f"SELECT {INVOICE_FIELDS} FROM enterprise_invoices WHERE tenant_id = %s AND month = %s",
        (tenant, month),
    ).fetchone()
    if required and row is None:
        raise HTTPException(404, "Invoice not found")
    return row


def _record_transition(conn, actor: Principal, month: date, operation: str, updates: str) -> dict:
    tenant = actor.tenant_id
    row = conn.execute(
        f"""
        UPDATE enterprise_invoices SET {updates} WHERE tenant_id = %s AND month = %s
        RETURNING {INVOICE_FIELDS}
        """, (tenant, month),
    ).fetchone()
    append_event(conn, tenant, actor.id, f"billing.invoice.{operation}", month.isoformat(), {})
    return row


def create_commercial_router() -> APIRouter:
    router = APIRouter(prefix="/billing")

    @router.get("/usage/{month}", response_model=MonthlyUsage)
    def monthly_usage(month: date, request: Request, actor: Actor):
        actor.require("owner", "admin", "auditor")
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            validate_current(conn, actor)
            return usage_month(conn, actor.tenant_id, month)

    @router.get("/invoices", response_model=InvoicePage)
    def list_invoices(
        request: Request, actor: Actor,
        limit: Annotated[int, Query(ge=1, le=100)] = 30,
        offset: Annotated[int, Query(ge=0, le=10000)] = 0,
    ):
        _require_test_billing(request)
        actor.require("owner", "admin", "auditor")
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            validate_current(conn, actor)
            return {"items": conn.execute(
                f"""
                SELECT {INVOICE_FIELDS} FROM enterprise_invoices WHERE tenant_id = %s
                ORDER BY month DESC LIMIT %s OFFSET %s
                """, (actor.tenant_id, limit, offset),
            ).fetchall()}

    @router.get("/invoices/{month}", response_model=Invoice)
    def invoice_detail(month: date, request: Request, actor: Actor):
        _require_test_billing(request)
        actor.require("owner", "admin", "auditor")
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            validate_current(conn, actor)
            return _invoice(conn, actor.tenant_id, month)

    @router.put("/invoices/{month}", response_model=Invoice, responses={201: {"model": Invoice}})
    def create_invoice(month: date, request: Request, response: Response, actor: Actor):
        _require_test_billing(request)
        actor.require("owner")
        tenant = actor.tenant_id
        with request.app.state.db.transaction(tenant) as conn:
            lock_organization(conn, tenant)
            validate_current(conn, actor)
            existing = _invoice(conn, tenant, month, required=False)
            if existing is not None:
                return existing
            usage = usage_month(conn, tenant, month)
            if not usage["closed"]:
                raise HTTPException(409, "The UTC billing month is still open")
            if usage["dispatches"] > (2**63 - 1) // TEST_UNIT_AMOUNT_MINOR:
                raise HTTPException(409, "The measured dispatch count exceeds the invoice amount range")
            row = conn.execute(
                f"""
                INSERT INTO enterprise_invoices (tenant_id,month,currency,dispatches,unit_amount_minor)
                VALUES (%s,%s,%s,%s,%s) RETURNING {INVOICE_FIELDS}
                """, (tenant, month, TEST_CURRENCY, usage["dispatches"], TEST_UNIT_AMOUNT_MINOR),
            ).fetchone()
            append_event(conn, tenant, actor.id, "billing.invoice.drafted", month.isoformat(), {
                "mode": LOCAL_TEST_PROVIDER, "dispatches": row["dispatches"],
                "amount_minor": row["amount_minor"], "currency": row["currency"],
            })
            response.status_code = 201
            return row

    @router.post("/invoices/{month}/finalize", response_model=Invoice)
    def finalize_invoice(month: date, request: Request, actor: Actor):
        _require_test_billing(request)
        actor.require("owner")
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            row = _invoice(conn, actor.tenant_id, month)
            if row["status"] == "void":
                raise HTTPException(409, "A void invoice cannot be finalized")
            if row["status"] != "draft":
                return row
            return _record_transition(conn, actor, month, "finalized", "status='open',finalized_at=clock_timestamp()")

    @router.post("/invoices/{month}/void", response_model=Invoice)
    def void_invoice(month: date, request: Request, actor: Actor):
        _require_test_billing(request)
        actor.require("owner")
        with request.app.state.db.transaction(actor.tenant_id) as conn:
            lock_organization(conn, actor.tenant_id)
            validate_current(conn, actor)
            row = _invoice(conn, actor.tenant_id, month)
            if row["status"] == "test_paid":
                raise HTTPException(409, "An invoice with a test payment cannot be voided")
            if row["status"] == "void":
                return row
            return _record_transition(conn, actor, month, "voided", "status='void',voided_at=clock_timestamp()")

    @router.post("/invoices/{month}/test-payment", response_model=Invoice)
    def record_test_payment(
        month: date, form: TestPaymentInput, request: Request, actor: Actor,
        idempotency_key: Annotated[str, Header(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._-]+$")],
    ):
        _require_test_billing(request)
        actor.require("owner")
        if form.provider != LOCAL_TEST_PROVIDER:
            raise HTTPException(422, "Use the local-test billing provider")
        provider: BillingProvider = LocalTestBillingProvider()
        key_digest = digest_json(idempotency_key)
        tenant = actor.tenant_id
        with request.app.state.db.transaction(tenant) as conn:
            lock_organization(conn, tenant)
            validate_current(conn, actor)
            row = _invoice(conn, tenant, month)
            existing = conn.execute(
                "SELECT month FROM enterprise_invoices WHERE tenant_id = %s AND payment_key_digest = %s",
                (tenant, key_digest),
            ).fetchone()
            if existing is not None:
                if existing["month"] != month:
                    raise HTTPException(409, "Payment idempotency key is already assigned to another invoice")
                return row
            if row["status"] != "open":
                raise HTTPException(409, "A test payment requires an open invoice")
            reference = provider.payment_reference(tenant, month, row["amount_minor"], row["currency"], key_digest)
            paid = conn.execute(
                f"""
                UPDATE enterprise_invoices
                SET status='test_paid',test_paid_at=clock_timestamp(),test_payment_id=%s,payment_key_digest=%s
                WHERE tenant_id = %s AND month = %s RETURNING {INVOICE_FIELDS}
                """, (reference, key_digest, tenant, month),
            ).fetchone()
            append_event(conn, tenant, actor.id, "billing.invoice.test_paid", month.isoformat(), {
                "provider": LOCAL_TEST_PROVIDER, "reference": reference,
                "amount_minor": paid["amount_minor"], "currency": paid["currency"],
            })
            return paid

    return router
