# SIEM push delivery

Syndra queues an event for each enabled collector in the same PostgreSQL transaction that appends the tenant's audit event. The separate SIEM worker sends events over HTTP and records the delivery status. Collector configuration can be managed by organization owners and security administrators. Organization-wide auditors can inspect delivery status.

## Configure a collector

Apply the enterprise database migrations before starting either process. Set `SYNDRA_ENTERPRISE_SIEM_COLLECTORS_FILE` to the same operator-reviewed JSON file for the control plane and the SIEM worker. Each entry binds one stable collector ID and endpoint to one tenant. The file supports up to eight collectors per tenant and 200 collectors overall.

The following setup targets a loopback collector in developer preview.

```json
[
  {
    "tenant_id": "demo",
    "id": "central",
    "url": "http://127.0.0.1:9000/ingest",
    "bearer_token_env": "SYNDRA_SIEM_TOKEN_DEMO",
    "allow_private": true
  }
]
```

Outside preview the endpoint must use HTTPS with a certificate valid for the literal IP address. Explicit approval is required for private addresses. Set the named bearer token environment variable in the SIEM worker. The control plane only needs the reviewed registry. The worker enforces certificate verification and connects directly without environment proxies or redirects.

Start `python -m agentbus.enterprise.siem_worker` with the restricted role in `SYNDRA_ENTERPRISE_DSN` and a comma-separated tenant list in `SYNDRA_ENTERPRISE_SIEM_TENANTS`. Set `SYNDRA_ENTERPRISE_PREVIEW=1` to match a preview control plane using the loopback example. The standalone worker can be restarted independently of the workflow runtime. Multiple instances can serve the same tenant.

Use a bearer token for an authorized Syndra principal to call these administration endpoints.

| Method | Path | Behavior |
| --- | --- | --- |
| GET | `/v1/security/siem/collectors` | List the caller's reviewed collector IDs, approval status, and enablement. |
| PUT | `/v1/security/siem/collectors/{id}` | Enable or disable a collector with `{"enabled": true}` or `{"enabled": false}`. |
| GET | `/v1/security/siem/collectors/{id}/deliveries` | Inspect delivery metadata by optional `state`, `before_sequence`, and `limit`. |
| POST | `/v1/security/siem/collectors/{id}/deliveries/{sequence}/retry` | Requeue a dead-letter delivery for an enabled collector. |

Enablement starts forward delivery. Use the [audit export interface](siem.md) to retrieve historical events. Disabling pauses queued deliveries and stops enqueueing new events. An active send may finish. Re-enabling resumes the queue for the same destination. Changing the URL or credential variable requires approval under a new collector ID. Rotate credential values in the existing variable and restart the worker to keep queued events bound to the same destination.

## Collector contract and recovery

Each request carries an `Authorization: Bearer` header, an `Idempotency-Key`, and a JSON body with `version` set to `1` and an `events` array containing one normalized Syndra audit event. The event includes its audit chain digest and sequence. Raw audit details and credential values are excluded from the body.

The collector should acknowledge durable acceptance with a 2xx status and deduplicate requests by `Idempotency-Key`. Delivery is at least once through retryable failures until the attempt budget is exhausted. The same key survives a worker crash, a fenced lease replacement, or a dead-letter retry. Events can arrive out of sequence when a retry or another worker is active.

Transport failures, 408, 429 and 5xx responses are retried up to five attempts with exponential delays starting at five seconds. The worker honors a numeric `Retry-After` up to five minutes. Other non-2xx responses go directly to the dead-letter view. Delivery status shows an HTTP status and a bounded error code. Collector URLs, authorization values, and remote response bodies are excluded from the administration API.

Acknowledged deliveries retain metadata and discard the queued payload. Dead-letter deliveries keep the projected event for authorized retry. This queue is separate from the canonical audit ledger and its retention and legal hold controls. Its delivery records currently have no automatic expiration.
