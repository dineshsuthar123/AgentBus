# Synchronous recovery and degraded operation

This continuation starts from qualification `edb596c9722fd0e0d0581222eebf19b85e8f20ee` and its frozen application `86a96edab06ba3210f09a55c417b876c3d4d9ac8`. The branch and local worktree matched that checkpoint. The OpenAPI contract, historic migration checksums, MCP Tasks setting, and hosted execution setting remain compatible. [Published baseline](dispatch-campaign.md)

## Profiles

| Dimension | Local evaluation | Synchronous HA evaluation |
| --- | --- | --- |
| Database | One local PostgreSQL server. Dispatch durability is explicitly `local` in the historical healthy reference. | PostgreSQL 17.9 under Patroni 4.1.5 with one etcd 3.6.6 member. Strict synchronous replication with one eligible standby, `remote_apply`, and timeline checks. |
| Failure domain | One Windows workstation | Three PostgreSQL containers on one Docker host, with one DCS member and watchdog off. |
| Authority | Preview bootstrap and auth | Load clone explicitly unenrolled. Binding, transition, and restore histories qualify their own protected operator-controlled authority. |
| Traffic | Existing rebuilt 25 arrivals/s reference on `b045c9a6eaa7c24a88fe6b7ab33613124466fc91` | Two API replicas and two workers. Each API/worker has one CPU and 512 MiB. PostgreSQL members each have one CPU and 512 MiB. Loopback Nginx, owned JSON/SSE peers, synthetic tenant identities. |
| Custody | Local operator-controlled data | Separate evidence experiment uses TLS witness, independent witness read credential, signed checkpoints and Studio evidence export. File archive readback and customer custody have distinct claims. |

The historical fixed/adaptive pairs, staircase, and combined pressure case used application `3ce868e8d0b8ca62d9ad964f7654297e3ae54911`. Its combined pressure outcome was 1,125 offers, 979 timely correct, 26 late correct, 118 refusals, and two read timeouts. Refusal p99 was 7.314 seconds, and successful p99 was 11.835 seconds. Its 11.500-second control sample included credential issuance, revocation, and subsequent use. The rebuilt healthy confirmation used local durability and ran for 45 seconds at 25 arrivals/s. [Historical evidence](evidence/campaign-operating-envelope.json) ? [Rebuilt local confirmation](evidence/campaign-candidate-open-25.json)

The synchronous plan compares the same cloned seed, images, resources and rates across fixed and adaptive policy. Both healthy and degraded cases use 25 arrivals/s. The additional closed-loop comparison retains the 37.30 successful journeys/s and 4.63-second p99 engineering targets. The healthy open-loop objective remains 99 percent on time. The 360-second sustained check spans the default PostgreSQL checkpoint interval and captures checkpoint and WAL statistics. The simulated production symptoms do not establish a customer SLA. [Predeclared plan](../../deploy/compose/ha-degradation-plan.json) ? [Overload and per-customer quotas](https://sre.google/sre-book/handling-overload/)

The harness accounts for terminal outcomes separately from enforcement observations. Revocation and lockdown measurements use actual API responses as the acknowledged boundary. The persisted audit timestamp is generated inside the transaction before commit. The harness independently observes the committed event afterwards and records its sequence and the observed dispatch epoch where applicable. Synthetic request IDs tie the client response timestamps to sanitized ingress logs and sampled application timing. The issuance-plus-revocation-plus-use sequence also remains available for comparison.

## Administrative binding

The historical CLI reported success after a real cancellation during synchronous replication and again on an identical retry while both followers stayed paused. The retry issued no fresh WAL. The corrected CLI used a guarded top-level commit and generated fresh WAL on each retry. It returned an explicit unsuccessful outcome on both cancelled attempts. Once acknowledgement resumed, the eligible standby contained the confirmed binding and exactly one recovery event. In the test, operator authority stayed quarantined until explicit activation. Neither reproduction used an external write target. [Before and after evidence](evidence/campaign-recovery-binding.json) ? [PostgreSQL top-level acknowledgement](https://www.postgresql.org/docs/17/warm-standby.html) ? [Patroni cancellation boundary](https://github.com/patroni/patroni/blob/v4.1.5/docs/replication_modes.rst)

## Recovery transitions

The same-identity physical restore used a real base backup and two named PostgreSQL recovery targets. The native PostgreSQL 18.6 run kept the same system identifier and database OID. The independent operator record was quarantined before either restore was exposed. The earlier restore rejected the stale credential and approval and could not bind against the retained later inventory. The reviewed restore retained the revocation, original receipt, and one already committed target write. This is enforcement of the operator recovery procedure. [Recovery interval evidence](evidence/recovery-intervals-dec8.json)

The DCS test keeps a pre-established restricted connection while the old primary still owns its lease. It checks an acknowledged operation in that interval, a cancelled acknowledgement with no external send, promotion, the former runtime fence, original operation identity, independently observed target history, and workflow advancement. The first local run reached successor verification and then received a transient HTTP 503 reading the receipt through the original pool. The bounded retry applies only to authenticated idempotent GETs. The first hosted application run passed the DCS transition. Its separate recovery-binding test exposed a race in the final observation probe. The fixture now pauses both followers before starting that CLI process and still requires a real replication wait and standby readback.

## Ingress and streaming diagnosis

The initial topology attempt failed before timing due to the extension statement syntax. The corrected pilot kept both observations. In the combined fixed pilot, 500 offers produced 367 timely, 34 late, 79 explicit refusals and 20 driver misses. The preissued revoke took 11.390 seconds, including 11.301 seconds connecting at ingress. It took 76.789 ms to respond inside the API. Reserved SQL connection acquisition used 0.054 ms, and the tracked organization lock took 37.113 ms. The separate issue-to-rejection sequence took 47 ms in that same run. These two observations support bounding connection setup rather than increasing the reserved SQL pool.

The slow-stream adaptive pilot produced 353 timely and 147 explicit refusals from 500 offers. Its successful sampled API p95 was 104 ms to headers and 1.273 seconds for slot occupancy. The fixture used valid MCP progress events and checked the terminal event. The proxy now bounds upstream connection setup at one second. Route read deadlines and retry policy are unchanged. Adaptive admission now learns from fully drained successful event streams and retains header timing for unary responses. It releases aborted streams without adding a successful sample. The application still defaults to off. [Proxy timeouts](https://nginx.org/en/docs/http/ngx_http_proxy_module.html) ? [Admission policy](../enterprise/admission.md)

## Synchronous capacity results

| Trial | Status | Offered | Timely | Late | Refused | Other | Driver misses | Unresolved | Success/s | Success p99 ms | Refusal p99 ms |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| healthy-fixed | observed | 875 | 781 | 5 | 89 | 0 | 0 | 0 | 20.925 | 3645 | 6127 |
| healthy-adaptive | observed | 875 | 868 | 0 | 7 | 0 | 0 | 0 | 24.689 | 743 | 136 |
| delayed-adaptive | observed | 875 | 825 | 0 | 50 | 0 | 0 | 0 | 23.353 | 561 | 34 |
| delayed-fixed | observed | 875 | 818 | 11 | 46 | 0 | 0 | 0 | 22.752 | 4754 | 5384 |
| api-loss-fixed | observed | 875 | 595 | 2 | 278 | 0 | 0 | 0 | 16.641 | 3664 | 2873 |
| api-loss-adaptive | observed | 875 | 771 | 0 | 104 | 0 | 0 | 0 | 21.902 | 1569 | 2020 |
| combined-adaptive | observed | 875 | 682 | 0 | 193 | 0 | 0 | 0 | 19.262 | 1859 | 1560 |
| combined-fixed | observed | 875 | 646 | 0 | 229 | 0 | 0 | 0 | 17.944 | 3465 | 1780 |
| slow-stream-fixed | observed | 875 | 828 | 0 | 47 | 0 | 0 | 0 | 22.861 | 1834 | 120 |
| slow-stream-adaptive | observed | 875 | 533 | 0 | 342 | 0 | 0 | 0 | 14.716 | 1457 | 59 |
| closed-adaptive | observed | 6336 | 1175 | 2 | 5159 | 0 | 0 | 0 | 24.441 | 3406 | 2485 |
| closed-fixed | observed | 6478 | 1243 | 7 | 5228 | 0 | 0 | 0 | 25.732 | 3953 | 2516 |
| sustained-fixed-degraded | observed | 5400 | 5361 | 0 | 39 | 0 | 0 | 0 | 14.874 | 1949 | 1161 |

| Trial | Drain s | Database growth bytes | WAL growth bytes | Checkpoints timed / requested | Peak ready jobs |
| --- | ---: | ---: | ---: | ---: | ---: |
| healthy-fixed | 2.562 | 4734976 | 8030272 | 0 / 0 | 15 |
| healthy-adaptive | 0.157 | 4603904 | 9317264 | 0 / 0 | 0 |
| delayed-adaptive | 0.328 | 4153344 | 7861896 | 0 / 0 | 1 |
| delayed-fixed | 1.437 | 5357568 | 9073088 | 1 / 0 | 7 |
| api-loss-fixed | 0.875 | 4218880 | 6440496 | 0 / 0 | 5 |
| api-loss-adaptive | 0.203 | 3932160 | 7484624 | 0 / 0 | 0 |
| combined-adaptive | 0.406 | 3571712 | 6670928 | 0 / 0 | 0 |
| combined-fixed | 1.0 | 4030464 | 6560216 | 0 / 0 | 3 |
| slow-stream-fixed | 1.219 | 4251648 | 7724904 | 0 / 0 | 0 |
| slow-stream-adaptive | 1.219 | 2826240 | 5065856 | 0 / 0 | 0 |
| closed-adaptive | 3.157 | 6701056 | 12153096 | 1 / 0 | 73 |
| closed-fixed | 3.578 | 7127040 | 11140352 | 0 / 0 | 104 |
| sustained-fixed-degraded | 0.438 | 20226048 | 47274352 | 1 / 0 | 0 |

Each p99 belongs to one trial. The JSON records sample counts, measurement boundaries, connection and ingress timings, and bounded control requests.

The healthy adaptive trial delivered 868 of 875 offers on time (99.2 percent), satisfying the 99 percent objective. Fixed delivered 781 on time (89.3 percent). At 100 closed-loop clients, both trials met the 4.63-second successful p99 target. Fixed reached 25.732 successful journeys/s and adaptive reached 24.441/s. Each fell short of 37.30/s.

In the combined case, the preissued revocation returned 204 in 1.031 seconds with adaptive admission and 1.406 seconds with fixed admission. In the API-loss adaptive case it returned 204 in 1.375 seconds. The first upstream connection attempt reached its one-second bound in these samples. In the separate slow-stream trials, adaptive reduced successful p99 from 1.834 to 1.457 seconds and increased refusals from 47 to 342. Fixed completed 828 on time and adaptive completed 533. These results support retaining opt-in admission and show that the stream feedback time alone does not identify a higher-goodput policy.

The predeclared six-minute fixed trial at 15 arrivals/s with 300 ms connector delay and the API interruption delivered 5,361 of 5,400 on time (99.28 percent), with 39 refusals and zero late, other, driver-missed or unresolved outcomes. The observed success rate was 14.874/s with successful p99 of 1.949 seconds. Drain took 0.438 seconds. Sampled peak ready jobs was zero. One timed checkpoint completed while database size grew by 20,226,048 bytes and WAL generation increased by 47,274,352 bytes. This establishes a measured lower-rate point on the same resources over one checkpoint. The trial does not establish long-run storage growth or a degraded service-level commitment.

The comparison reports each observed phase, tenant, operation, control sample and source hash separately. The single trial for each condition leaves variance unmeasured. [Trial evidence](evidence/ha-synchronous-degradation-dec8.json) ? [Earlier attempts and checkpoint checks](evidence/ha-continuation-checkpoint-evidence.json) ? [Qualification manifest](evidence/ha-degradation-qualification-manifest.json)

## Protected evaluation journey

The signed invoice fixture uses explicit local durability, separate writer and observer credentials, project-scoped persistent SQLite target history, TLS witness, and archive readback. The retained target was force-recreated after response loss and worker death. Its original operation and revision remained, with exactly one target mutation. The observer verified the original effect at 15.125 seconds and advanced the workflow at 29.360 seconds after worker loss. A signed checkpoint at sequence 20 retained the open dispatch. The final head at sequence 26 resolved it and covered the 25-event Studio export. Verification checked signature, live HTTPS witness and archive readback. It rejected missing and altered inventory, a wrong trust anchor, and unavailable witness and archive. The local file profile establishes readback. Independent administrative ownership and immutable retention remain external. [Observed qualification](evidence/campaign-signed-mediation-e31c5a12/qualification.json) ? [Download signed invoice bundle](evidence/campaign-signed-mediation-e31c5a12/signed-invoice-evidence.zip)

## Exact-head delivery

The candidate verifier derives the required jobs from both workflow definitions at the candidate commit. It verifies exact branch, source, repository, workflow path, successful completion of every required job, artifact run identity and hashes, provenance, and installed-wheel acceptance. The independent observation workflow uploads a durable JSON record after the two required workflows finish. The observation does not change the tested commit. The final dry fixture profile, GitHub Actions artifacts and baseline executions have separate source identifiers.

From a clean checkout of the frozen application, build the service and Studio images from its Git archive and label both images with the full OCI `org.opencontainers.image.revision`. Configure the local Compose fixture with `python deploy/compose/dev.py configure`. Use a local Docker context and install the Enterprise Python extra. The runner creates an owned Patroni profile and independently clones one freshly migrated seed for each trial.

```powershell
python -m scripts.enterprise_ha_load --application <frozen-application-sha> --service-image <pinned-api-image> --studio-image <pinned-studio-image> --peer-image <pinned-peer-image> --output .tmp/owned-synchronous-load
python -m scripts.enterprise_ha_load_summary .tmp/owned-synchronous-load --require-complete --json-output .tmp/load-summary.json --markdown-output .tmp/load-summary.md
```

The delivery verification requires GitHub CLI authentication, Python 3.12, and PostgreSQL client/server tools on PATH for the fresh installed Enterprise fixture. Use a clean checkout of the exact qualification commit.

```powershell
python -m pip install PyYAML==6.0.3
python -m scripts.verify_enterprise_candidate --commit <qualification-sha> --output .tmp/verified-continuation
```
