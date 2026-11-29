# Subscription usage and local test invoices

The existing `configure-subscription` operator command assigns an evaluation or business plan. Each plan sets monthly dispatch, registered agent, and human seat limits. An evaluation plan supports 5 human seats, and a business plan supports 250. Each enabled human account occupies one seat, including owners and active SCIM users. Disabling an account releases its seat. Service agents and inactive directory accounts consume zero seats. A downgrade leaves existing accounts enabled and blocks additions or reactivations until seats are available. Organizations without a configured subscription have an unlimited seat count. Trial expiry, subscription suspension, and cancellation block new agent registrations and dispatches.

`GET /v1/billing` shows the current subscription, account quotas, and human seat usage. Owners, admins, and auditors with organization-wide access can query `GET /v1/billing/usage/{month}` for a particular UTC month. Use the first calendar day as `month`, such as `2026-07-01`. The count measures dispatch permits granted by the existing action service. A dispatch counts in the same transaction that records its permit. The count describes granted permits even when the external attempt later fails.

In Studio, the Organization view includes seat occupancy and a UTC month picker for the usage report. The same view shows the local invoice controls when the API reports that test billing is enabled.

## Local test invoices

Enable the existing Enterprise preview setting `SYNDRA_ENTERPRISE_PREVIEW=1` to use the local invoice API. The test tariff is 2 USD minor units per metered dispatch. An invoice copies the closed month's count at creation. The database protects the stored quantity, currency, unit rate, and computed total from service updates. The test ledger accepts a zero-usage month. All invoices and receipts in this API are synthetic.

| Request | Role | Result |
| --- | --- | --- |
| `PUT /v1/billing/invoices/{month}` | Owner | Create the closed month's draft or return its existing invoice |
| `GET /v1/billing/invoices` | Owner, admin, auditor | List invoices in descending month order with `limit` and `offset` |
| `GET /v1/billing/invoices/{month}` | Owner, admin, auditor | Read the stored invoice |
| `POST /v1/billing/invoices/{month}/finalize` | Owner | Open the draft for a test payment |
| `POST /v1/billing/invoices/{month}/test-payment` | Owner | Record a `test_paid` receipt for the open invoice |
| `POST /v1/billing/invoices/{month}/void` | Owner | Permanently void a draft or open invoice |

For a test payment, send `{"provider":"local-test"}` and an `Idempotency-Key` header. Repeating the same key for that invoice returns its original receipt. Reusing it for another invoice in the organization returns HTTP 409. The adapter computes its reference locally and uses zero merchant credentials. Finalization and voiding are retry-safe. The existing organization audit chain records each state change once, including the synthetic receipt reference when present.

This slice covers dispatch-based monthly usage and invoice simulation. The optional Stripe sandbox receiver records signed refunds and terminal cancellations in a separate ledger. Additional usage metrics, negotiated rates, tax, merchant settlement, and production invoice processing remain open. [Stripe sandbox webhook contract](stripe-sandbox.md)

The targeted Studio component checks run from `studio` with `npm test -- src/enterprise/Billing.test.tsx`. For a real browser smoke, start Studio and the API on the same loopback origin. Use a fresh preview organization with an evaluation subscription, one owner seat, and seven metered dispatches in a closed month. From `studio`, run `node scripts/enterprise-billing-smoke.mjs` with `SYNDRA_ENTERPRISE_BILLING_BROWSER_ORIGIN`, `SYNDRA_ENTERPRISE_BILLING_BROWSER_TOKEN` and `SYNDRA_ENTERPRISE_BILLING_BROWSER_MONTH` set for that disposable fixture.
