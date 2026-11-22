"""Verify invoice and seat invariants through real HTTP and restricted PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
from threading import Barrier, Event

import pytest

from test_control_plane import add_agent, add_member, client, network_app, success, tenants  # noqa: F401

import psycopg
from psycopg.rows import dict_row

from agentbus.enterprise import commercial
from agentbus.enterprise.app import create_app
from agentbus.enterprise.billing import configure_subscription, is_seat_limit_exceeded
from agentbus.enterprise.db import scoped_transaction
from agentbus.enterprise.scim_protocol import GROUP, USER


def _admin():
    return psycopg.connect(
        os.environ["SYNDRA_ENTERPRISE_TEST_ADMIN_DSN"], row_factory=dict_row, autocommit=True,
    )


def _invoice_path(month):
    return f"/v1/billing/invoices/{month}"


def _test_payment(api, path, key, provider="local-test"):
    return api.post(
        f"{path}/test-payment", headers={"Idempotency-Key": key}, json={"provider": provider},
    )


def test_closed_month_invoices_and_test_payment_are_tenant_scoped_and_idempotent(tenants, monkeypatch):
    (alpha, beta), settings = tenants
    tenant = alpha["tenant_id"]
    with _admin() as db, scoped_transaction(db, tenant):
        periods = db.execute(
            """
            SELECT date_trunc('month', clock_timestamp() AT TIME ZONE 'UTC')::date AS current,
                   (date_trunc('month', clock_timestamp() AT TIME ZONE 'UTC') - interval '1 month')::date AS recent,
                   (date_trunc('month', clock_timestamp() AT TIME ZONE 'UTC') - interval '2 months')::date AS earlier
            """,
        ).fetchone()
        db.execute(
            """
            INSERT INTO enterprise_dispatch_meter (tenant_id,month,dispatched)
            VALUES (%s,%s,7),(%s,%s,3)
            """, (tenant, periods["recent"], beta["tenant_id"], periods["recent"]),
        )

    current, recent, earlier = (periods[key].isoformat() for key in ("current", "recent", "earlier"))
    path, older = _invoice_path(recent), _invoice_path(earlier)
    token = alpha["credential"]["token"]
    with network_app(settings) as url, network_app(settings) as second_url:
        with client(url, token) as owner, client(second_url, token) as replica:
            with client(url, beta["credential"]["token"]) as outsider:
                assert success(owner.get(f"/v1/billing/usage/{recent}")) == {
                    "month": recent, "closed": True, "dispatches": 7,
                }
                assert success(outsider.get(f"/v1/billing/usage/{recent}"))["dispatches"] == 3
                assert success(owner.get(f"/v1/billing/usage/{current}"))["closed"] is False
                assert owner.put(_invoice_path(current)).status_code == 409
                assert owner.put(_invoice_path(f"{recent[:8]}15")).status_code == 422
                assert outsider.get(path).status_code == 404
                assert success(outsider.get("/v1/billing/invoices"))["items"] == []
                viewer = add_member(owner, "billing-viewer", "viewer")
                auditor = add_member(owner, "billing-auditor", "auditor")
                with client(url, viewer) as restricted:
                    assert restricted.get(f"/v1/billing/usage/{recent}").status_code == 403
                with ThreadPoolExecutor(max_workers=2) as pool:
                    created = list(pool.map(lambda api: api.put(path), (owner, replica)))
                assert sorted(response.status_code for response in created) == [200, 201]
                draft = created[0].json()
                assert created[1].json() == draft
                assert draft["status"] == "draft"
                assert (draft["dispatches"], draft["unit_amount_minor"], draft["amount_minor"]) == (7, 2, 14)
                with client(url, auditor) as audit_read:
                    assert success(audit_read.get(path)) == draft
                    assert audit_read.post(f"{path}/finalize").status_code == 403
                    success(owner.put("/v1/members/billing-auditor/resource-scope", json={"project": "billing-test"}))
                    assert audit_read.get(path).status_code == 403
                assert _test_payment(owner, path, "checkout-repeat").status_code == 409
                finalized = success(owner.post(f"{path}/finalize"))
                assert finalized["status"] == "open"
                assert success(replica.post(f"{path}/finalize")) == finalized
                assert _test_payment(owner, path, "checkout-repeat", "live-merchant").status_code == 422

                def interrupted_audit(*args, **kwargs):
                    raise psycopg.OperationalError("Injected failure before recording the audit event")

                with monkeypatch.context() as interruption:
                    interruption.setattr(commercial, "append_event", interrupted_audit)
                    assert _test_payment(owner, path, "checkout-repeat").status_code == 503
                assert success(owner.get(path)) == finalized
                with ThreadPoolExecutor(max_workers=2) as pool:
                    receipts = list(pool.map(lambda api: success(_test_payment(api, path, "checkout-repeat")), (owner, replica)))
                receipt = receipts[0]
                assert receipt == receipts[1]
                assert receipt["status"] == "test_paid"
                assert receipt["test_payment_id"].startswith("test_")
                assert "payment_key_digest" not in receipt and "checkout-repeat" not in str(receipt)
                assert success(owner.put(path)) == receipt
                assert _test_payment(owner, path, "checkout-other").status_code == 409
                assert owner.post(f"{path}/void").status_code == 409

                assert success(owner.put(older), 201)["amount_minor"] == 0
                success(owner.post(f"{older}/finalize"))
                assert _test_payment(owner, older, "checkout-repeat").status_code == 409
                voided = success(owner.post(f"{older}/void"))
                assert voided["status"] == "void"
                assert success(owner.post(f"{older}/void")) == voided
                assert owner.post(f"{older}/finalize").status_code == 409
                assert _test_payment(owner, older, "checkout-other").status_code == 409
                assert [row["month"] for row in success(owner.get("/v1/billing/invoices", params={"limit": 1}))["items"]] == [recent]

                other = success(outsider.put(path), 201)
                assert other["dispatches"] == 3 and other["amount_minor"] == 6
                success(outsider.post(f"{path}/finalize"))
                other_receipt = success(_test_payment(outsider, path, "checkout-repeat"))
                assert other_receipt["test_payment_id"] != receipt["test_payment_id"]

    with psycopg.connect(settings.dsn, row_factory=dict_row, autocommit=True) as db:
        with scoped_transaction(db, tenant):
            assert db.execute("SELECT count(*) AS size FROM enterprise_invoices").fetchone()["size"] == 2
            assert db.execute(
                "SELECT month FROM enterprise_invoices WHERE tenant_id=%s", (beta["tenant_id"],),
            ).fetchall() == []
            events = db.execute(
                "SELECT kind,details FROM audit_events WHERE target_id=%s AND kind LIKE 'billing.invoice.%%' ORDER BY sequence",
                (recent,),
            ).fetchall()
            assert [event["kind"] for event in events] == [
                "billing.invoice.drafted", "billing.invoice.finalized", "billing.invoice.test_paid",
            ]
            assert events[-1]["details"]["reference"] == receipt["test_payment_id"]
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                db.execute("UPDATE enterprise_invoices SET dispatches=300")


def test_test_billing_fails_closed_without_preview(tenants):
    (alpha, _), settings = tenants
    app = create_app(settings)
    # Keep the local owner credential usable but exercise the non-preview policy for billing.
    app.state.settings = replace(settings, preview=False)
    token = alpha["credential"]["token"]
    with network_app(app) as url, client(url, token) as owner:
        assert success(owner.get("/v1/billing"))["test_invoices_enabled"] is False
        assert owner.put(_invoice_path("2000-01-01")).status_code == 404
        assert owner.get("/v1/billing/invoices").status_code == 404
        assert _test_payment(owner, _invoice_path("2000-01-01"), "preview-disabled").status_code == 404
        assert success(owner.get("/v1/billing/usage/2000-01-01"))["dispatches"] == 0


def test_seat_limit_spans_normal_members_and_scim_provisioning(tenants):
    (alpha, beta), settings = tenants
    tenant = alpha["tenant_id"]
    with _admin() as db, scoped_transaction(db, tenant):
        configure_subscription(db, tenant, "evaluation", "active", None)
    token = alpha["credential"]["token"]
    with network_app(settings) as url, network_app(settings) as second_url:
        with client(url, token) as owner, client(second_url, token) as replica:
            for index in range(3):
                success(owner.post("/v1/members", json={"id": f"seat-{index}", "role": "viewer"}), 201)
            inactive = success(owner.post("/scim/v2/Users", json={
                "schemas": [USER], "userName": "inactive", "active": False,
            }), 201)
            add_agent(owner, "external.update")
            billing = success(owner.get("/v1/billing"))
            assert billing["test_invoices_enabled"] is True
            assert billing["seats"] == {"active_humans": 4, "limit": 5}
            with ThreadPoolExecutor(max_workers=2) as pool:
                directory_activation = pool.submit(owner.patch, f"/scim/v2/Users/{inactive['id']}", json={
                    "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                    "Operations": [{"op": "replace", "path": "active", "value": True}],
                })
                member_create = pool.submit(replica.post, "/v1/members", json={"id": "last-seat", "role": "viewer"})
                directory, member = directory_activation.result(), member_create.result()
            expected = (directory.status_code, member.status_code)
            assert expected in ((200, 429), (429, 201)), (directory.text, member.text)
            assert success(owner.get("/v1/billing"))["seats"] == {"active_humans": 5, "limit": 5}
            denied = owner.post("/scim/v2/Users", json={"schemas": [USER], "userName": "over-capacity"})
            assert denied.status_code == 429
            assert denied.headers["content-type"] == "application/scim+json"
            assert denied.json()["schemas"] == ["urn:ietf:params:scim:api:messages:2.0:Error"]
            success(owner.delete("/v1/members/seat-0"), 204)
            success(owner.post("/scim/v2/Users", json={"schemas": [USER], "userName": "reclaimed-seat"}), 201)
            with client(url, beta["credential"]["token"]) as outsider:
                assert success(outsider.get("/v1/billing"))["seats"] == {"active_humans": 1, "limit": None}
            with psycopg.connect(settings.dsn, row_factory=dict_row, autocommit=True) as service:
                with pytest.raises(psycopg.errors.CheckViolation) as limit:
                    with scoped_transaction(service, tenant):
                        service.execute(
                            "INSERT INTO principals (tenant_id,id,role) VALUES (%s,'direct-seat','viewer')", (tenant,),
                        )
                assert is_seat_limit_exceeded(limit.value)


def test_seat_limit_serializes_restricted_database_writers(tenants):
    (alpha, _), settings = tenants
    tenant = alpha["tenant_id"]
    with _admin() as db, scoped_transaction(db, tenant):
        configure_subscription(db, tenant, "evaluation", "active", None)
        db.execute(
            """
            INSERT INTO principals (tenant_id,id,role)
            SELECT %s, id, 'viewer' FROM unnest(ARRAY['already-one','already-two','already-three']) AS id
            """, (tenant,),
        )

    start = Barrier(2)

    def claim_seat(member, synchronize):
        with psycopg.connect(settings.dsn, autocommit=True) as db:
            try:
                with scoped_transaction(db, tenant):
                    synchronize()
                    db.execute("INSERT INTO principals (tenant_id,id,role) VALUES (%s,%s,'viewer')", (tenant, member))
            except psycopg.errors.CheckViolation as error:
                assert is_seat_limit_exceeded(error)
                return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        contenders = [
            pool.submit(claim_seat, member, lambda: start.wait(timeout=5))
            for member in ("contender-one", "contender-two")
        ]
        assert sorted(contender.result() for contender in contenders) == [False, True]

    with _admin() as db, scoped_transaction(db, tenant):
        configure_subscription(db, tenant, "business", "active", None)

    started = Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with _admin() as db, scoped_transaction(db, tenant):
            configure_subscription(db, tenant, "evaluation", "active", None)
            attempted = pool.submit(claim_seat, "after-plan-change", started.set)
            assert started.wait(timeout=5)
        assert attempted.result() is False



def test_downgrade_preserves_existing_users_and_group_relationships(tenants):
    (alpha, _), settings = tenants
    tenant = alpha["tenant_id"]
    token = alpha["credential"]["token"]
    with network_app(settings) as url, client(url, token) as owner:
        assert success(owner.get("/v1/billing"))["seats"] == {"active_humans": 1, "limit": None}
        existing = [
            success(owner.post("/scim/v2/Users", json={"schemas": [USER], "userName": f"existing-{index}"}), 201)
            for index in range(5)
        ]
        members = [{"value": user["id"]} for user in existing[:2]]
        group = success(owner.post("/scim/v2/Groups", json={
            "schemas": [GROUP], "displayName": "Existing team", "members": members,
        }), 201)
        group_path = "/scim/v2/Groups/" + group["id"]
        with _admin() as db, scoped_transaction(db, tenant):
            configure_subscription(db, tenant, "evaluation", "active", None)

        assert success(owner.get("/v1/billing"))["seats"] == {"active_humans": 6, "limit": 5}
        assert success(owner.get(group_path)) == group
        for user in existing:
            assert success(owner.get("/scim/v2/Users/" + user["id"]))["active"] is True

        renamed = success(owner.put(group_path, json={
            "schemas": [GROUP], "displayName": "Renamed team", "members": members,
        }))
        assert renamed["displayName"] == "Renamed team"
        assert renamed["members"] == group["members"]
