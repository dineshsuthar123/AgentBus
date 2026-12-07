# Verified HTTP connector writes

The business HTTP reference connector changes the status of an invoice in an operator-owned application. It uses a single conditional write and independently reads the target application's durable operation and revision records. The connector issues a versioned observation through the existing enterprise receipt API.

The catalog supports reviewed Git branch advances, exact Kubernetes Deployment scaling and a narrowly scoped GitHub text-commit profile. [Verified Git ref advances](git-connector.md) ? [Verified Kubernetes Deployment scaling](kubernetes-connector.md) ? [Verified GitHub text commits](github-connector.md)

## Capability contract

| Field | Supported behavior |
| --- | --- |
| Operation | `http.business.invoice.set_status` |
| Resource | `invoice:<connector-name>:<invoice-id>`, with bounded lower-case path components |
| Input | `expected_revision` is a JSON integer. `status` is `approved` or `voided`. Extra properties fail validation. |
| Approval | The policy must require explicit approval. The action fingerprint binds the exact resource and arguments, agent revision, current policy version, and a digest of the connector configuration and contract version. |
| Dispatch | One persisted permit sends at most one conditional HTTP write. The target must enforce its immutable operation key and revision precondition transactionally. |
| Verification | A read identity queries the durable operation record and, for an applied change, a separate historical revision. Both must match the operation key, invoice and approved request. |
| Recovery | A replacement process holds a fenced lease and performs read-only reconciliation. Pending evidence is retried with bounded delay and a two-minute deadline. |
| Cancellation | An authorized owner may cancel before the dispatch marker is consumed. An existing marker means the target might apply the change and requires observation. |
| Receipt | The existing content-digest-v1 receipt contains a version 2 observation with connector identity, operation ID, revision, evidence digests and the verification outcome. |

An approval must remain valid at permit creation and again when the application consumes the permit. The grant and action state, budget consumption, immutable intent and outbox are committed together. The connector consumes a single-use marker before leaving PostgreSQL to call the target. An expired unused permit converges to `CANCELLED_BEFORE_EFFECT`. A consumed marker moves recovery to read-only operation even if the writer exited before its first response. A stale probe cannot settle the action or overwrite a stronger observation.

The target may have committed if the connection closes or the caller loses its response. An HTTP acknowledgement confers no verification. An immutable conflict record yields `CONFLICT`. A matching applied marker with an independently recorded incorrect state yields `PARTIAL_SUCCESS`. Pending or inconsistent evidence reaches `UNCERTAIN` at the deadline and flags the receipt for operator review. Investigate those receipts against the target's operation ID before issuing another business operation.

## Operator configuration

Configure the same `SYNDRA_ENTERPRISE_EFFECT_CONNECTORS` catalog file on API and reconciliation workers. The file contains tenant, name, revision, origin, and the names of separately provisioned writer and observer credential environment variables.

```json
[
  {
    "tenant": "preview",
    "name": "billing",
    "revision": "1",
    "origin": "http://127.0.0.1:19865",
    "writer_credential_env": "SYNDRA_BILLING_WRITE",
    "observer_credential_env": "SYNDRA_BILLING_OBSERVE"
  }
]
```

Preview accepts a numeric loopback HTTP origin. A configured production origin requires HTTPS and certificate verification for a pinned public IP address. The caller supplies the invoice ID and the exact approved mutation. The operator catalog determines the location and credentials. The transport disables redirects and environment proxies, bounds request duration and caps evidence responses at 8 KiB. Each credential binding is unique within the catalog. The target must provide distinct tenant-scoped writer and read identities and enforce their permissions. Rotate underlying credentials in the configured environment and keep the exact reviewed connection profile available for outstanding reconciliations.

## Target API

| Method and route | Required behavior |
| --- | --- |
| `PATCH /v1/invoices/{invoice}/status` | The writer sends an `If-Match` header with the expected numeric revision in quotes, an `Idempotency-Key` header with the immutable operation ID, and a JSON object with `status`. Record the request and its terminal result atomically with any revision change. |
| `GET /v1/operations/{operation_id}` | The reader obtains `operation_id`, `invoice`, `expected_revision`, requested `status`, `result` of `applied` or `conflict`, and observed `revision`. A missing record keeps the outcome pending. |
| `GET /v1/invoices/{invoice}/revisions/{revision}` | The reader obtains the immutable `invoice`, `revision`, `status` and creating `operation_id` from the historical application state. |

Retain the independent operation and revision records across application restarts and for at least the verification window. A conflict record carries the authoritative revision that rejected the write. To establish the reference guarantee on another target, verify these atomicity and read-authority properties on that installation.

Submit and approve through the normal action API, execute through `POST /v1/actions/{id}/execute`, inspect progress through `GET /v1/actions/{id}`, and read completed evidence through `GET /v1/actions/{id}/receipt`. An authorized operator can request an immediate read-only probe while no other worker owns its lease through `POST /v1/actions/{id}/reconcile`.

The reference profile was exercised against a disposable TCP service with its own SQLite domain transaction and separately authorized reader, plus the restricted enterprise PostgreSQL role. The tests cover multi-stage review, a changed connector profile, foreign tenant isolation, response loss, partial changes, conflicting revisions, unconsumed permits, a stale probe fence, and a process exit after the target commit. The proof boundary depends on the target's durable history and independently authorized read path. GitHub and Kubernetes mutations, merchant charging and other business APIs require their own reviewed adapters and qualification. [Connector tests](../../tests/enterprise/test_external_effects.py)
