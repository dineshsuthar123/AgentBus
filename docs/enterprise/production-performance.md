# Enterprise performance campaign

The matched comparison tested `02bedd7960c7e8506797aadbec2d4a0caff1df21` and the performance revision `3ccc116bf2c53166fd75fb9a6263e376fa39f8bb`. The candidate image reused the baseline image and overlaid the exact enterprise source tree, so both arms used the same system and Python dependencies. Each trial began from an independent clone of one PostgreSQL 17.9 snapshot. The workstation used an AMD Ryzen 7 8845HS with eight cores and 16 threads. Docker Desktop reported approximately 8.0 GB of memory. The API had one CPU and a 512 MiB limit. Nginx allowed up to 128 proxied connections. [Performance evidence](../enterprise-readiness/evidence/production-performance.json)

## Matched workload

The existing mixed operation cycle and 250 ms client pacing ran unchanged. Both arms used the same two tenants, two connectors and single worker. The closed-loop trials ran 100 clients for 90 seconds per arm in alternating baseline, candidate, candidate, baseline order.

| Arm | Successful journeys/s | Successful p99 | Intentional refusals | Other failures |
| --- | ---: | ---: | ---: | ---: |
| Baseline 1 | 18.009 | 22.046 s | 124 | 22 |
| Candidate 1 | 20.313 | 20.125 s | 146 | 15 |
| Candidate 2 | 19.075 | 23.172 s | 124 | 13 |
| Baseline 2 | 19.248 | 21.422 s | 129 | 16 |

Mean successful throughput increased from 18.63 to 19.69 journeys/s, or 5.7%. The mean of the two reported p99 measurements moved from 21.73 to 21.65 seconds. Intentional refusal p99 ranged from 0.828 to 1.125 seconds across the four trials. The 100-client targets of 37.30 successful journeys/s and 4.63 seconds p99 remain unmet. The per-tenant results show service in both tenants throughout the measured profiles. These trials do not establish a starvation guarantee under arbitrary load.

Each 60-second open-loop mixed trial scheduled exactly 1,200 arrivals at 20/s and counted all outcomes. Both passed all 1,200 journeys. Successful p99 was 681 ms on the baseline and 618 ms on the candidate. The harness accounts for local scheduling misses and a full load-driver queue separately from service refusals. It measures rejected and failed journey latency independently of successful latency.

| Candidate standalone profile | Scheduled rate | Successful / offered | Intentional refusals | Successful p99 |
| --- | ---: | ---: | ---: | ---: |
| Policy evaluation | 40/s | 1,000 / 1,000 | 0 | 225 ms |
| Gateway reads | 20/s | 491 / 500 | 9 | 3.134 s |
| Approved counter write and observation | 15/s | 375 / 375 | 0 | 3.017 s |
| Workflow execution | 15/s | 375 / 375 | 0 | 1.133 s |

The standalone profiles ran for 25 seconds. The gateway refused nine arrivals at its configured boundary with a refusal p99 of 484 ms. The workload uses a 25-second per-journey deadline and includes drain time in the reported throughput.

## Where time went

The 120-second baseline diagnostic recorded 10,760 calls to the tenant organization lock, averaging 93.16 ms each. PostgreSQL sampled both tuple and transaction-ID waits. The organization row serializes current dispatch authority, resource accounting, and the audit head. Summed statement duration includes concurrent waits. Application profiling kept the permission checks and audit records in the write transaction. [PostgreSQL statement statistics](https://www.postgresql.org/docs/17/pgstatstatements.html)

In a restricted-role execution plan with 76,230 tenant actions and 13,211 tenant jobs, the rolling action summary switched from a parallel sequential scan to an index-only scan. Execution time was 55.736 ms before and 13.313 ms after. The job-status summary moved from 10.557 ms to 1.397 ms. The new action index covers the rolling window and status fields. The API now reads all summary groups in one statement and retains the existing tenant rules. The audit insertion and head update share one SQL statement. Job capacity and candidate selection share a statement, and an attempt row and its job transition share another.

The separate 45-second, 10-client instrumented pass collected 1,606 request traces. These percentiles describe the instrumented workload.

| Phase | p50 | p95 | p99 |
| --- | ---: | ---: | ---: |
| Nginx residual after upstream response | 0 ms | 1.0 ms | 1.0 ms |
| Request body read and middleware entry | 0.043 ms | 0.112 ms | 0.204 ms |
| PostgreSQL connection acquisition | 0.014 ms | 0.029 ms | 0.064 ms |
| Tenant organization row lock | 0.298 ms | 11.782 ms | 55.383 ms |
| Database transaction including commit | 3.807 ms | 33.283 ms | 90.617 ms |
| Policy evaluation span | 0.039 ms | 0.081 ms | 0.246 ms |
| MCP upstream span | 2.44 ms | 45.43 ms | 59.99 ms |
| Workflow available-to-claim age | 248.21 ms | 472.24 ms | 524.69 ms |
| Workflow attempt execution span | 5.239 ms | 26.87 ms | 62.98 ms |

The event-loop heartbeat averaged 1.65 ms late over 589 observations. The largest sampled delay was 161.91 ms. The residual recorded by Nginx includes its request handling and downstream delivery at millisecond resolution. These independent percentiles describe overlapping phases and cannot be added. PostgreSQL reported the credential lookup at 0.068 ms mean in the initial baseline diagnostic. The application also exports credential-validation and gateway authority timings when profiling is enabled.

## Storage capacity

The earlier 60-minute reference run on `02bedd796` grew the database by 225,787,904 bytes and recorded 215,927 audit events and 757,203 collector spans over 93,873 successful journeys. This corresponds to about 2.41 kB of measured database growth, 2.30 audit events and 8.07 collected spans per successful journey. At a constant 20 successful journeys/s for 30 days with the same mix and retention, these ratios project approximately 124.7 GB of database growth, 119.2 million audit events and 418.2 million collected spans. These are linear planning estimates from the reference run. WAL, replicas, backup copies, collector storage format and autovacuum behavior require separate measurements. [Reference campaign](../enterprise-readiness/continuation-verification.md)

The existing ledger records all mandatory events. Trace sampling and the OpenTelemetry processor queue can be configured independently of that ledger. `SYNDRA_ENTERPRISE_PROFILE=1` enables detailed phase events and loop sampling for a controlled capture. Leave detailed collector output confined to disposable traffic.

## Reproduction

Use the disposable Compose project and a snapshot of its PostgreSQL database. Stop API and worker processes before taking the seed snapshot. Run `VACUUM ANALYZE` on the seed once, then create one disposable database per trial with `createdb --template <seed>`. Set `SYNDRA_ENTERPRISE_LOAD_DATABASE` to that clone before starting Compose with the chosen service image. Record the image revision with the existing OCI label. Reset `pg_stat_statements` between trials only on the disposable database server.

```powershell
python -m scripts.enterprise_mixed_load --clients 100 --seconds 90 --think-ms 250 --output closed.json
python -m scripts.enterprise_mixed_load --clients 100 --seconds 60 --arrival-rate 20 --output open.json
python -m scripts.enterprise_mixed_load --clients 100 --seconds 25 --profile policy --arrival-rate 40 --output policy.json
```

To reproduce the five-minute stable run on the frozen application, use the mixed profile with `--clients 100 --seconds 300 --arrival-rate 20` and omit `--interrupt-at`. [Frozen application results](../enterprise-readiness/production-campaign.md)

The other isolated profiles are `gateway`, `approved-write` and `workflow`. Use new clones for interrupted workloads and pass `--interrupt-at` to record an MCP peer interruption. The protected SQL diagnostic uses `pg_stat_activity`, `pg_blocking_pids`, `pg_stat_statements` and `EXPLAIN (ANALYZE, BUFFERS)` in the disposable environment. [Compose workload setup](local-qualification.md)
