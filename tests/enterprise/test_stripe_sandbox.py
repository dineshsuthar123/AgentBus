"""Exercise Stripe snapshot signatures and sandbox projection in native enterprise HTTP."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from datetime import date
import hashlib
import hmac
import json
import os
from secrets import token_urlsafe
import time

import pytest

from test_control_plane import add_agent, client, create_app, httpx, network_app, psycopg, success, tenants

from psycopg.rows import dict_row

from agentbus.enterprise.billing import configure_subscription
from agentbus.enterprise.db import scoped_transaction
from agentbus.enterprise.stripe_sandbox import (
    load_stripe_sandbox_destinations, verify_stripe_signature,
)


_VERSION = "2025-03-31.basil"
_PATH = "/v1/billing/stripe-sandbox"


def _secret():
    return "whsec_" + token_urlsafe(24)


def _signed(body, secret, now, *, other=None):
    message = str(now).encode() + b"." + body
    output = f"t={now},v1={hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()}"
    if other:
        output += ",v1=" + hmac.new(other.encode(), message, hashlib.sha256).hexdigest()
    return output


def _envelope(name, event_type, data, *, at, **overrides):
    return {
        "id": f"evt_{name}", "object": "event", "api_version": _VERSION, "created": at, "livemode": False,
        "type": event_type, "data": {"object": data}, **overrides,
    }


def _refund(name, refund, status, *, at, amount=4, payment="pi_Alpha", **fields):
    event_type = "refund.failed" if status == "failed" else "refund.updated"
    return _envelope(name, event_type, {
        "id": f"re_{refund}", "object": "refund", "payment_intent": payment, "amount": amount,
        "currency": "usd", "status": status,
        "metadata": {"customer note": "café", "requested_org": "not-a-tenant-binding"},
    }, at=at, **fields)


def _cancellation(name, *, at, subscription="sub_Alpha", customer="cus_Alpha", ended=None):
    return _envelope(name, "customer.subscription.deleted", {
        "id": subscription, "object": "subscription", "customer": customer,
        "status": "canceled", "ended_at": at - 2 if ended is None else ended,
    }, at=at)


def _body(event):
    return json.dumps(event, ensure_ascii=False, indent=1).encode("utf-8")


@pytest.fixture
def merchant(tmp_path, monkeypatch):
    secrets = (_secret(), _secret(), _secret())
    names = ("SYNDRA_STRIPE_SANDBOX_ALPHA", "SYNDRA_STRIPE_SANDBOX_ALPHA_OLD", "SYNDRA_STRIPE_SANDBOX_BETA")
    for name, secret in zip(names, secrets, strict=True):
        monkeypatch.setenv(name, secret)
    file = tmp_path / "stripe-sandbox.json"

    def catalog(alpha, beta, *, preview=True):
        file.write_text(json.dumps([
            {"name": "alpha", "tenant": alpha, "signing_secret_env": names[0],
             "previous_signing_secret_env": names[1], "api_version": _VERSION},
            {"name": "beta", "tenant": beta, "signing_secret_env": names[2], "api_version": _VERSION},
        ]), encoding="utf-8")
        return load_stripe_sandbox_destinations(str(file), preview=preview)

    return secrets, catalog, names


@pytest.fixture
def checkout(tenants, merchant, tmp_path):
    (alpha, beta), settings = tenants
    secrets, catalog, _ = merchant
    alpha_id, beta_id = alpha["tenant_id"], beta["tenant_id"]
    catalog(alpha_id, beta_id)
    month = date(2020, 1, 1)
    with psycopg.connect(os.environ["SYNDRA_ENTERPRISE_TEST_ADMIN_DSN"], autocommit=True, row_factory=dict_row) as admin:
        for tenant, destination, suffix in ((alpha_id, "alpha", "Alpha"), (beta_id, "beta", "Beta")):
            with scoped_transaction(admin, tenant):
                configure_subscription(admin, tenant, "business", "active", None)
                admin.execute(
                    """
                    INSERT INTO enterprise_invoices
                        (tenant_id,month,currency,dispatches,unit_amount_minor,status,finalized_at)
                    VALUES (%s,%s,'USD',5,2,'open',clock_timestamp())
                    """, (tenant, month),
                )
                admin.execute(
                    """
                    INSERT INTO stripe_sandbox_payment_bindings (tenant_id,destination,payment_intent_id,invoice_month)
                    VALUES (%s,%s,%s,%s)
                    """, (tenant, destination, f"pi_{suffix}", month),
                )
                admin.execute(
                    """
                    INSERT INTO stripe_sandbox_subscription_bindings (tenant_id,destination,subscription_id,customer_id)
                    VALUES (%s,%s,%s,%s)
                    """, (tenant, destination, f"sub_{suffix}", f"cus_{suffix}"),
                )

    with ExitStack() as stack:
        urls = []
        apis = []
        for _ in range(2):
            api = create_app(replace(settings, stripe_sandbox_destinations=str(tmp_path / "stripe-sandbox.json")))
            urls.append(stack.enter_context(network_app(api)))
            apis.append(api)
        owner = stack.enter_context(client(urls[0], alpha["credential"]["token"]))
        other = stack.enter_context(client(urls[0], beta["credential"]["token"]))
        wires = [stack.enter_context(httpx.Client(base_url=url, timeout=5, trust_env=False)) for url in urls]
        yield {
            "app": apis[0], "wires": wires, "owner": owner, "other": other, "tenant": alpha_id,
            "secrets": secrets, "time": int(time.time()), "invoice": f"{_PATH}/invoices/{month.isoformat()}",
        }


def _deliver(checkout, event, *, destination="alpha", secret=None, wire=0, timestamp=None, body=None, headers=None):
    sent = _body(event) if body is None else body
    signature = _signed(sent, secret or checkout["secrets"][0],
                        int(time.time()) if timestamp is None else timestamp)
    return checkout["wires"][wire].post(f"{_PATH}/webhooks/{destination}", content=sent, headers={
        "content-type": "application/json", "Stripe-Signature": signature, **(headers or {}),
    })


def test_signature_matches_official_sdk_for_exact_bytes_and_rotation(merchant):
    stripe = pytest.importorskip("stripe")
    (fresh, old, _), _, _ = merchant
    now = int(time.time())
    snapshot = _refund("Signature", "Alpha", "pending", at=now - 1)
    body = _body(snapshot)
    signature = _signed(body, fresh, now, other=old)
    event = stripe.Webhook.construct_event(body, signature, old)
    assert event.id == snapshot["id"]
    assert verify_stripe_signature(body, signature, (old.encode(),), now=now)
    assert verify_stripe_signature(body, signature + ",v0=ignored", (fresh.encode(),), now=now)
    assert not verify_stripe_signature(body + b" ", signature, (fresh.encode(),), now=now)
    assert not verify_stripe_signature(body, signature, (fresh.encode(),), now=now + 301)
    assert not verify_stripe_signature(body, signature, (fresh.encode(),), now=now - 301)
    assert not verify_stripe_signature(body, signature + f",t={now}", (fresh.encode(),), now=now)


def test_destination_catalog_separates_custody_and_requires_preview(merchant, monkeypatch):
    (fresh, _, _), catalog, names = merchant
    assert set(catalog("alpha", "beta")) == {"alpha", "beta"}
    assert fresh not in repr(catalog("alpha", "beta"))
    with pytest.raises(ValueError, match="require enterprise preview"):
        catalog("alpha", "beta", preview=False)
    monkeypatch.setenv(names[2], fresh)
    with pytest.raises(ValueError, match="Duplicate Stripe sandbox"):
        catalog("alpha", "beta")


def test_stripe_rejects_invalid_signatures_live_mode_and_foreign_bindings(checkout):
    now = checkout["time"]
    event = _refund("TheEvent", "Alpha", "succeeded", at=now - 1)
    forged = _signed(_body(event), checkout["secrets"][0], now)
    assert _deliver(checkout, event, body=_body(event) + b" ", headers={"Stripe-Signature": forged}).status_code == 400
    assert _deliver(checkout, event, timestamp=now - 305).status_code == 400
    assert _deliver(checkout, event, timestamp=now + 305).status_code == 400
    assert _deliver(checkout, event, destination="unknown").status_code == 404
    assert _deliver(checkout, event, destination="beta").status_code == 400
    assert _deliver(checkout, {**event, "livemode": True}).status_code == 400
    assert _deliver(checkout, {**event, "livemode": 0}).status_code == 400
    assert _deliver(checkout, {**event, "api_version": "2024-10-28.acacia"}).status_code == 400
    assert _deliver(checkout, {**event, "account": "acct_Connected"}).status_code == 400
    assert _deliver(checkout, event, body=b" " * (128 * 1024 + 1)).status_code == 413
    assert _deliver(checkout, _refund("Foreign", "Alpha", "succeeded", at=now, payment="pi_Beta")).status_code == 409
    assert success(checkout["owner"].get(checkout["invoice"]))["refunded_minor"] == 0
    assert success(checkout["other"].get(checkout["invoice"]))["payment_intent_id"] == "pi_Beta"
    assert all("billing.stripe_sandbox" not in row["kind"]
               for row in success(checkout["owner"].get("/v1/audit/export"))["events"])


def test_stripe_refunds_converge_on_one_projection_across_two_api_replicas(checkout):
    now = checkout["time"]
    pending = _refund("Pending", "First", "pending", at=now - 10)
    assert success(_deliver(checkout, pending)) == {"disposition": "applied", "duplicate": False}
    assert success(checkout["owner"].get(checkout["invoice"]))["refunded_minor"] == 0
    stable = _refund("Paid", "First", "succeeded", at=now - 5)
    with ThreadPoolExecutor(2) as workers:
        futures = [workers.submit(_deliver, checkout, stable, wire=index) for index in range(2)]
        responses = [success(future.result(timeout=8)) for future in futures]
    assert [item["duplicate"] for item in responses].count(True) == 1
    assert all(item["disposition"] == "applied" for item in responses)
    assert _deliver(checkout, _refund("Paid", "First", "succeeded", at=now - 5, amount=5)).status_code == 409
    rotation = _refund("Older", "First", "pending", at=now - 7)
    assert success(_deliver(checkout, rotation, secret=checkout["secrets"][1]))["disposition"] == "ignored"
    assert success(_deliver(checkout, _refund("Again", "First", "succeeded", at=now)))["disposition"] == "ignored"

    assert success(_deliver(checkout, _refund("Cancelled", "Second", "canceled", at=now)))["disposition"] == "applied"
    assert success(_deliver(checkout, _refund("Conflict", "First", "failed", at=now)))["disposition"] == "review_required"
    assert success(_deliver(checkout, _refund("Over", "Third", "succeeded", at=now, amount=7)))["disposition"] == "review_required"
    assert success(_deliver(checkout, _refund("Exact", "Fourth", "succeeded", at=now, amount=6)))["disposition"] == "applied"

    result = success(checkout["owner"].get(checkout["invoice"], params={"limit": 1}))
    assert result["review_required"] and result["refunded_minor"] == result["amount_minor"] == 10
    following = success(checkout["owner"].get(checkout["invoice"], params={"after": result["next_after"]}))
    assert {item["status"] for item in result["refunds"] + following["refunds"]} == {"succeeded", "canceled"}
    assert success(checkout["other"].get(checkout["invoice"]))["refunded_minor"] == 0
    audit = success(checkout["owner"].get("/v1/audit/export"))
    assert audit["integrity_valid"]
    events = [event for event in audit["events"] if event["kind"].startswith("billing.stripe_sandbox.")]
    assert len(events) == 6
    assert all("not-a-tenant-binding" not in json.dumps(event) for event in events)
    legacy = success(checkout["owner"].get(checkout["invoice"].replace("/stripe-sandbox", "")))
    assert legacy["status"] == "open" and legacy["test_payment_id"] is None


def test_stripe_sandbox_cancellation_has_no_effect_on_actual_entitlements(checkout):
    now = checkout["time"]
    owner, url = checkout["owner"], f"{_PATH}/subscription"
    assert success(owner.get(url))["status"] == "bound"
    assert _deliver(checkout, _cancellation("ForeignSub", at=now, subscription="sub_Beta",
                                            customer="cus_Beta")).status_code == 409
    assert _deliver(checkout, _cancellation("WrongCustomer", at=now, customer="cus_Beta")).status_code == 409
    event = _cancellation("Deleted", at=now)
    assert success(_deliver(checkout, event)) == {"disposition": "applied", "duplicate": False}
    assert success(_deliver(checkout, event, wire=1))["duplicate"]
    assert success(_deliver(checkout, _cancellation("AgainSub", at=now + 1, ended=now - 2)))["disposition"] == "ignored"
    conflict = _cancellation("DifferentEnd", at=now + 1, ended=now - 1)
    assert success(_deliver(checkout, conflict))["disposition"] == "review_required"
    assert success(owner.get(url)) == {"subscription_id": "sub_Alpha", "ended_at": now - 2,
                                      "status": "cancelled", "review_required": True}
    assert success(checkout["other"].get(url))["status"] == "bound"
    assert success(owner.get("/v1/billing"))["subscription"]["entitled"] is True
    add_agent(owner, "postgres.counter.set")

    with checkout["app"].state.db.transaction(checkout["tenant"]) as restricted:
        assert restricted.execute("SELECT count(*) AS total FROM stripe_sandbox_payment_bindings").fetchone()["total"] == 1
    with checkout["app"].state.db.transaction(checkout["tenant"]) as restricted:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            restricted.execute("DELETE FROM stripe_sandbox_subscription_bindings")
