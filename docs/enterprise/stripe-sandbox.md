# Stripe sandbox refunds and subscription cancellation

The Stripe sandbox receiver verifies Stripe v1 snapshot webhooks and stores refund and terminal cancellation observations for operator-bound sandbox objects. Stripe sends the HTTP request. The receiver takes only endpoint signing secrets and makes no outbound merchant calls. Its state is separate from invoice settlement and real organization entitlements.

## Enable the local receiver

Set `SYNDRA_ENTERPRISE_PREVIEW=1` and point `SYNDRA_ENTERPRISE_STRIPE_SANDBOX_DESTINATIONS` to an operator-owned JSON catalog. Mount the same catalog and environment on every API replica. Use an endpoint secret from the Stripe test environment when qualifying an actual sandbox. The local automated fixture generates its own signing keys. Use one destination per tenant and separate secrets between destinations.

```json
[
  {
    "name": "local-preview",
    "tenant": "preview",
    "api_version": "2025-03-31.basil",
    "signing_secret_env": "SYNDRA_STRIPE_PREVIEW_WEBHOOK"
  }
]
```

During a signing-key rotation, set `previous_signing_secret_env` to the previous key's environment variable and restart the replicas with both keys in place. Remove the previous reference and key when its overlap ends. Each request is authenticated against the exact bytes and current delivery timestamp. The receiver bounds the signed body to 128 KiB and the delivery clock skew to five minutes. Pinned snapshot API versions, sandbox mode and a standalone account delivery are required. [Stripe signature verification and rotation](https://docs.stripe.com/webhooks#verify-webhook-signatures)

Before sending a supported webhook, a migration or operations administrator must insert the corresponding sandbox object binding. Match the payment intent to a finalized USD enterprise invoice and the sandbox subscription to the tenant's existing local subscription. The runtime database role can read these bindings. The event body cannot enroll or transfer either object.

```sql
INSERT INTO syndra_enterprise.stripe_sandbox_payment_bindings
    (tenant_id, destination, payment_intent_id, invoice_month)
VALUES ('preview', 'local-preview', 'pi_DisposableFixture', DATE '2026-10-01');

INSERT INTO syndra_enterprise.stripe_sandbox_subscription_bindings
    (tenant_id, destination, subscription_id, customer_id)
VALUES ('preview', 'local-preview', 'sub_DisposableFixture', 'cus_DisposableFixture');
```

## Requests and observable outcomes

| Request | Authorization | Result |
| --- | --- | --- |
| `POST /v1/billing/stripe-sandbox/webhooks/{destination}` | Stripe `Stripe-Signature` header | Record one signed event, acknowledge a duplicate, or report a review-required discrepancy |
| `GET /v1/billing/stripe-sandbox/invoices/{month}` | Organization-wide owner, admin or auditor | Return the bound sandbox payment, confirmed refund total in minor USD units, review flag, and a bounded cursor page of refunds |
| `GET /v1/billing/stripe-sandbox/subscription` | Organization-wide owner, admin or auditor | Return the bound sandbox subscription, its terminal cancellation timestamp when present, and its review flag |

The webhook receiver accepts these snapshot events.

- `refund.created`, `refund.updated`, and `refund.failed` track the standard refund states. A matching payment intent ID, refund ID, amount, currency and provider event timestamp determine the projection. Only succeeded refunds contribute to the total. The combined total is capped by the bound invoice. [Stripe refund object](https://docs.stripe.com/api/refunds/object)
- `customer.subscription.deleted` records a matching subscription and customer's terminal cancellation. Each binding has at most one recorded end timestamp. The local subscription remains the authority for access and quotas. [Stripe subscription object](https://docs.stripe.com/api/subscriptions/object) · [Stripe snapshot event types](https://docs.stripe.com/api/events/types)

The projection, immutable event receipt and relevant organization audit event commit together. Retried deliveries of a previously recorded event keep the original disposition. Reusing an event ID for conflicting projected fields returns HTTP 409. The same state delivered under a new event ID has no repeated effect. Older snapshots and terminal repeats do not reverse a terminal refund. Conflicting terminal states or end timestamps and excessive refund amounts are visible as `review_required`. Review the provider's sandbox state before acting on conflicting records. Event metadata, contact details, signing secrets and raw bodies are excluded from stored evidence. [Stripe duplicate delivery guidance](https://docs.stripe.com/webhooks#handle-duplicate-events)

Unknown destinations are unavailable by default. A valid signature with a missing operator binding returns HTTP 409 so the operator can establish the binding before redelivery. Invalid signatures, incorrect snapshot versions, live-mode events, and connected-account or organization-context events are rejected. Other signed snapshot types are acknowledged without a projection.

Qualification covers a deterministic local merchant fixture, the independent Stripe Python SDK signature verifier, two TCP API replicas, and an isolated restricted-role PostgreSQL database. Live merchant enrollment, settlement, outbound refunds, scheduling and recurring invoices require separate implementation and qualification. [Webhook integration tests](../../tests/enterprise/test_stripe_sandbox.py)
