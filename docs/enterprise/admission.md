# Enterprise admission control

The admission layer exposes an opt-in per-API-process execution limit. The SQL authorization, scoped dispatch meters, connection limits, worker fencing and connector bulkheads continue to make their existing decisions. Admission can reject work before those decisions. Passing admission never grants permission to dispatch.

Set `SYNDRA_ENTERPRISE_ADMISSION` to `off`, `fixed` or `adaptive`. Helm exposes the same mode through `api.admission`. The optional Compose override enables fixed mode unless the operator selects another mode. [Compose override](../../deploy/compose/admission.override.yaml)

| Setting | Default |
| --- | ---: |
| `SYNDRA_ENTERPRISE_ADMISSION_MIN` | 4 |
| `SYNDRA_ENTERPRISE_ADMISSION_INITIAL` | 16 |
| `SYNDRA_ENTERPRISE_ADMISSION_MAX` | 24 |
| `SYNDRA_ENTERPRISE_ADMISSION_TENANT` | 12 |
| `SYNDRA_ENTERPRISE_ADMISSION_CONTROL` | 8 |

Both active modes reject excess requests before the app reads their bodies. After authentication, an execution request can occupy at most half the current execution slots for its tenant, capped by the configured tenant limit. The bookkeeping holds one entry per active authenticated tenant. The execution slot lasts through body streaming and is released on cancellation. An optional `X-Syndra-Deadline-Ms` from 1 through 120,000 lets a caller set an admission budget when sending a request. Admission checks the remaining time after authentication against the recent successful response-time estimate. The existing operation and peer deadlines still apply.

Adaptive mode compares recent and longer moving averages of successful request observations. Unary requests use response-header time. Event streams use elapsed time through the final body send, so an early progress frame cannot hide occupied capacity. Aborted streams release capacity without adding a successful observation. The controller sheds when service time rises and increases capacity only after a saturated sampling window. Both modes return HTTP 429 with `Retry-After: 1` and a bounded `X-Syndra-Admission` reason. JSON-RPC transports preserve their error envelopes. Capacity estimates can vary with workload mix and replicas. The controller has no distributed authority to allocate financial or connector quotas. [Netflix Gradient2 implementation](https://github.com/Netflix/concurrency-limits/blob/main/concurrency-limits-core/src/main/java/com/netflix/concurrency/limits/limit/Gradient2Limit.java) · [Google SRE overload handling](https://sre.google/sre-book/handling-overload/)

The packaged proxy reserves eight of its 128 upstream connections for selected control routes. Active API admission reserves up to four of the same 12 SQL connection slots for those routes in a separate restricted-role pool. This covers lockdown, revocation, policy changes, selected cancellation and reconciliation routes, and health probes. Endpoint authorization still runs on each request. SQL row conflicts can delay a control operation, and direct pressure against the control routes can exhaust their own slots. A2A cancellation shares the transport's execution lane. [Route classification](../../agentbus/enterprise/admission.py) · [NGINX connection admission](https://nginx.org/en/docs/http/ngx_http_limit_conn_module.html)
