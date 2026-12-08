# Enterprise dispatch and delivery qualification

The starting source was the qualified distributed-architecture checkpoint. The existing 111 HTTP paths, authority epochs, durable outbox, scope-bound workflows, and audit chain form the compatibility baseline. The campaign adds an opt-in PostgreSQL synchronous dispatch profile, independently controlled restore incarnation, a protected Studio invoice journey, and exact-head GitHub qualification. [Starting qualification](distributed-architecture.md)

## Authority and effect matrix

| Invariant | Linearization and evidence | Status |
| --- | --- | --- |
| Tenant, project and environment scope | Tenant RLS and current principal, workspace scope and resource checks run before the authoritative write. The external adapter has a distinct reviewed identity. Evidence export is tenant-scoped. The protected invoice journey uses different principals for dispatch and review. [Authority kernel](../enterprise/authority-kernel.md) | Implemented and exercised |
| Exact approval and permit | The authorization transaction locks current scope and binds policy, agent revision, reviewed arguments and resource precondition. The committed action or outbox marker consumes the permit. A changed argument gets 409 and a workflow-reserved action cannot dispatch through the ordinary synchronous endpoint. [Verified connectors](../enterprise/verified-connectors.md) | Implemented and exercised |
| Authoritative budget | Conditional usage and reservation writes commit with the request or permit. Stable request identity carries any held amount into settlement. An independently verified use can settle the old hold once. A hard spend claim still depends on the provider enforcing the reviewed maximum input, maximum output and price. A provider overrun is accounted for and blocks the pricing revision. [Model governance](../enterprise/model-governance.md) | Implemented and exercised for the local ledger. Live vendor spend guarantees blocked on external qualification. |
| Cancellation and revocation | The governing identity and policy write commits under the exclusive authority barrier. Undispatched work needs fresh authority. Local cancellation cannot retract a request the target already accepted. A past effect remains in history, and reversal is a separate authorized operation. [Authority kernel](../enterprise/authority-kernel.md) | Implemented and exercised |
| Durable permission | The dispatcher initiates target I/O after its authoritative write transaction returns a successful qualified commit. In the synchronous profile, a cancellation warning or lost commit response leaves the attempt unconfirmed and cannot be consumed as new permission. PostgreSQL and Patroni settings determine eligibility, acknowledgement and old-primary fencing. [PostgreSQL synchronous commit](https://www.postgresql.org/docs/17/runtime-config-wal.html#GUC-SYNCHRONOUS-COMMIT) | Implemented and exercised on the owned HA profile |
| Attempt and recipient fences | The current lease and fence authorize workflow advancement. Independent observation handles already-marked operations. A suspended former worker cannot advance the successor's workflow. Recipient-side rejection was exercised for the controlled invoice credential after rotation. Connectors with preconditions and no recipient generation provide only their documented guarantees. [Chubby sequencers](https://www.usenix.org/legacy/event/osdi06/tech/full_papers/burrows/burrows_html/) | Implemented and exercised within each tested profile |
| Restore and ownership | The restored PostgreSQL image cannot self-authorize. The opted-in guard uses independent operator-controlled state, a fresh deployment incarnation and an exact audited restore boundary. Source and target also need their own fences. Static cell routing carries no authority to transfer ownership. [Cell transfer conditions](../enterprise/cells.md) | Restore guard implemented and exercised. Automated cross-cell ownership transfer is missing. |
| Evidence completeness | An authoritative transaction writes its mandatory audit event atomically. Committed, independently observed, signed, witnessed and retained states have separate meanings. The witness can detect rollback against an independently retained head. An unobserved interval can contain effects. [Audit checkpoints](../enterprise/audit-checkpoints.md) | Implemented and exercised for the owned archive and witness. Live vendor custody is unqualified. |

## Failure model

The hosted PostgreSQL 17.9, Patroni 4.1.5 and etcd 3.6.6 fixture rejected two downgrade attempts. While the dispatcher waited for the standby it sent zero requests. After the standby acknowledged, one request completed. Cancelling the replication wait left a locally visible marker and zero target calls, including a retry. After an acknowledged dispatch, primary loss and a lost target response recovered the original verified receipt with one target write in 22.228 seconds. DCS isolation retained an application socket to the former primary at fault injection. After eligible promotion the former primary rejected writes, with zero target calls, in 30.688 seconds. [Exact hosted job](https://github.com/dineshsuthar123/AgentBus/actions/runs/47893220191/job/146888751509) ? [Hosted HA evidence](evidence/campaign-patroni-hosted.json)

- The Patroni fixture allows only a synchronous eligible follower to promote. An application can still reach the old primary while it loses DCS access. The test waits for a successor and verifies that the former primary rejects writes. Its single etcd member and common physical host delimit the result. [HA profile](../enterprise/postgresql-dispatch-ha.md)
- The restore fixture keeps the target's newer history while rolling PostgreSQL back to before dispatch and revocation. The gate rejects the stale approval and credential and refuses activation against the independently retained newer audit inventory. The reviewed current restore retains the revocation and original verified receipt. An operator still needs independently protected authority state, revocation and budget reconciliation, and fencing at the database, network and recipient where supported. Same-identity PITR requires explicit quarantine. [Recovery incarnation](../enterprise/recovery-incarnation.md)
- The protected invoice client gets no writer or observer credential. Its restricted network rejects direct target access. Studio reviewers see the exact invoice, argument and version binding. The external write commits once despite response loss and worker death. The successor preserves the operation ID and verifies the independent receipt and revision. Incident lockdown revokes further use. A separate verifier checks the declared event inventory and target history. The fixture product export is unsigned and unwitnessed. [Mediation fixture](../enterprise/mediation.md)
- The API and Studio expose committed event count, verified business outcomes, confirmed checkpoint signature, independent witness read and verified archive read. The last three advance together with the durable publication record. A partial attempt can have an external receipt without a persisted publication. Archive readback records a successful read at publication. The active storage policy determines retention. The separate inventory verifier reconstructs every leaf and verifies signed prefix continuity, range coverage, a pinned checkpoint and optional freshness. It reports open permits and unresolved outcomes. [Audit custody](../enterprise/audit-checkpoints.md) ? [Inventory verification](../enterprise/audit-inventory-verifier.md)
- Tenant ownership remains under the authority gate during static cell routing. The router fails closed for unknown hosts and access to the wrong cell. Independent API and database interruptions test logical cell isolation. The cells share one router, Docker engine and host. Actual production deployments also depend on deployed identity, signing, witness, network and telemetry services. An offline transfer needs drained work or a retained manifest of unknowns, a durable former-writer fence, trusted state transfer and reviewed destination activation. The fixture exercises stale identity and recovery fencing. A complete production cross-cell ownership transfer is unqualified. [Cell architecture](../enterprise/cells.md)

The rebuilt Compose images completed the protected invoice journey in 66.656 seconds including 18.953 seconds of setup. Four direct target probes were blocked. The worker exited with signal status 137 after the target committed. The observer verified the target in 14.406 seconds from worker loss and the workflow advanced in 29.422 seconds. The independent verification covered 25 audit events and one external write at revision 1. East also shed 116 of 128 pressure requests while west served 16 authenticated probes. West then passed 16 of 16 probes during each east API and database outage. [Invoice evidence](evidence/campaign-mediation-b045/result.json) ? [Cell evidence](evidence/campaign-cell-isolation.json)

## Controlled operation

The reported 7,500 of 7,500 at 25 arrivals/s and 551 ms p99, and both 100-client trials, remain in the original evidence. The 37.30 successful journeys/s and 4.63-second p99 values are internal engineering thresholds. The earlier comparison between replica counts measures scaling with additional capacity.

The new plan isolates admission mode on the same packaged application, two API replicas and two workers. Both policies use the same dependency image, peer program, database seed and resource limits. The five pairs keep their predeclared order and use distinct seed clones, ten seconds of warmup and 45 seconds of measurement. The open-loop staircase uses fixed arrival times and stops escalation if deadline goodput falls below 99 percent or the final two samples have at least two seconds of ready queue age. The 25/s pressure case concentrates requests on a slow peer, probes credential revocation and interrupts one API replica. [Predeclared plan](../../deploy/compose/operating-envelope.json) · [Open and closed models](https://grafana.com/docs/k6/latest/using-k6/scenarios/concepts/open-vs-closed/) · [Cell sizing](https://docs.aws.amazon.com/wellarchitected/latest/reducing-scope-of-impact-with-cell-based-architecture/known-and-respect-your-cells-limit.html)

Offered records include driver losses. Scheduled records woke during the measurement window. Launched records entered the driver. Confirmed admission is a successful first operation response observed by the driver. A request timeout can leave the actual server admission unknown. Correct outcomes, deadline completions, policy decisions and verified business writes are counted independently. PostgreSQL lock diagnostics include completed waits logged at the fixture threshold. None of the recorded trial percentiles are averaged into a pooled percentile.

## Predeclared operating envelope

The December 7 run used service `3ce868e8d0b8ca62d9ad964f7654297e3ae54911`, harness `c1482127642ffdb25bd96193692a95ca38f21f18`, a fresh clone of `arch_seed_dec3` for each of the 15 trials, and two API and two worker replicas. Each trial warmed up for 10 seconds and scheduled work over 45 seconds. The paired mode comparison retained the same 100 closed-loop clients, 250 ms think time, and optional worker wake configuration. Docker reported 16 logical CPUs and 7.41 GiB for the fixture.

Each paired cell shows successful journeys/s including drain, successful p99 in seconds, deadline goodput/s, and execution/tenant refusals. Deadline goodput counts correct terminal outcomes within 4.63 seconds of offer and divides by 45 seconds. Eligible work may complete in the trailing drain. The separately recorded within-window rate counts only work completed by the 45-second boundary.

| Pair | First mode | Fixed | Adaptive |
| ---: | --- | --- | --- |
| 1 | fixed | 31.311 / 3.375 / 32.689 / 4646/198 | 39.598 / 4.891 / 40.689 / 965/309 |
| 2 | adaptive | 37.419 / 6.266 / 36.911 / 413/45 | 45.917 / 4.515 / 46.844 / 822/328 |
| 3 | adaptive | 37.556 / 6.265 / 36.467 / 602/44 | 42.341 / 4.234 / 42.956 / 1610/638 |
| 4 | fixed | 31.721 / 7.235 / 32.000 / 1681/111 | 41.630 / 4.687 / 43.244 / 1093/514 |
| 5 | fixed | 34.594 / 6.703 / 33.756 / 368/23 | 38.624 / 4.532 / 39.600 / 1637/601 |

Adaptive led in 5/5 pairs for both rates. Mean successful throughput was 34.520 fixed and 41.622 adaptive, a 20.6% increase. Mean deadline goodput was 34.365 and 42.667, a 24.2% increase. Adaptive met both historical targets of 37.30 successful journeys/s and 4.63 seconds p99 in 3/5 trials. Fixed met both in 0/5. Fixed refused 8,131/16,285 offered journeys (49.9%). Adaptive refused 8,517/18,211 (46.8%). All ten trials recorded zero driver misses and other failures. Closed-loop clients made different numbers of offers as completions and refusals changed.

Trial throughput ranged from 31.311 to 37.556 fixed and 38.624 to 45.917 adaptive. Four resource samples per trial showed API replica peaks up to 103.32% fixed and 102.51% adaptive against a one-vCPU limit per replica. Peak API memory reached 98.8 and 96.3 MiB against 512 MiB each. Database peak CPU reached 64.25% and 73.65%. Fixed recorded up to 123 ready jobs, 26.905 seconds oldest age and 553 logged waits above 150 ms per trial. Adaptive peaks were one ready job, 0.563 seconds and 132 logged waits. Coarse snapshots, overlapping lock waits and short trials leave continuous saturation and the causes of run-to-run variability unresolved.

### Fixed open-loop staircase

The predeclared runner stops higher rates when fewer than 99% of offered journeys finish by 4.63 seconds or both trailing samples show an oldest ready job at least two seconds old. Every executed rate passed both rules. Neither trailing sample showed a ready job at any rung. No offered journey was refused, missed by the driver, or failed at these four rates.

| Offered/s | Within deadline | Within 45s | Successful/s with drain | Deadline goodput/s | Successful p99 | Drain |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 20 | 900/900 | 898 | 19.828 | 20.000 | 556 ms | 0.391 s |
| 25 | 1,125/1,125 | 1,124 | 24.992 | 25.000 | 554 ms | 0.015 s |
| 30 | 1,350/1,350 | 1,348 | 29.948 | 30.000 | 553 ms | 0.078 s |
| 35 | 1,575/1,575 | 1,573 | 34.771 | 35.000 | 707 ms | 0.297 s |

The highest tested passing rate was 35 arrivals/s for 45 seconds under the healthy fixed profile. The plan ended at 35 arrivals/s. The final queue sample was taken after drain, and the short window and sparse sampling leave sustained capacity and interim queue peaks unqualified.

### Noisy tenant, API interruption, and control probe

At 25 offered journeys/s, the east MCP peer added 300 ms. One API replica stopped at 22.156 seconds and restart was reported at 30.656 seconds. The driver recorded 1,005/1,125 correct completions, 979 within deadline, 118 explicit refusals, and two other failures. The observed rates were 22.172 successful/s with 0.328 seconds of drain, and 21.756 deadline goodput/s. Successful p99 rose to 11.835 seconds. Refusal p99 was 7.314 seconds.

| Tenant | Offered | Correct | By deadline | Execution / tenant refusals | Other failures |
| --- | ---: | ---: | ---: | ---: | ---: |
| `benchmark-alpha` | 844 | 740 | 723 | 35 / 67 | 2 |
| `benchmark-beta` | 281 | 265 | 256 | 16 / 0 | 0 |

Both read timeouts were on the noisy tenant's east peer requests. The mixed tenant completed 54 independently verified counter writes. Its separate credential issue, revoke, and check sequence began during the outage and took 11.500 seconds end to end. Revocation returned 204 and the revoked credential returned 401 on its next use. That single observed control result establishes eventual enforcement in this fixture. The pressure run fell below the healthy staircase's 99% deadline rule.

The one predeclared 25 arrivals/s confirmation on the rebuilt runtime completed all 1,125 offered journeys within both their deadlines and the 45-second measurement window. Successful p99 was 557 ms, with 113 independently verified business writes, zero refusals and zero drain. The confirmation used local database durability. It provides one final-source healthy reference sample. [Machine-readable operating envelope](evidence/campaign-operating-envelope.json) ? [Rebuilt-runtime confirmation](evidence/campaign-candidate-open-25.json)

## Worker placement and recovery

In the historical co-located sample, both worker replicas were on the interrupted node. The control plane observed node loss at 49.969 seconds and a new job was verified at 58.953 seconds. In the new two-node fixture, each node started with one ready worker. The job submitted after node stop was verified on the original surviving worker at 5.766 seconds, before the controller marked the failed node unready at 48.094 seconds. Its first replacement was scheduled at 52.578 seconds and both workers were ready at 53.453 seconds. PostgreSQL measured 0.271 seconds from enqueue to first claim and 0.006 seconds from claim to finish. This new digest job had no prior lease or external effect. In-flight effect reconciliation was exercised separately with the suspended worker and protected invoice tests. [Historical recovery](distributed-architecture.md) ? [Two-node placement evidence](evidence/campaign-worker-spread.json)

The Helm setting is opt-in per worker pool and prefers spreading by hostname. The existing fencing and lease settings were used. The exact chart passed default and enabled render checks. The dedicated Kubernetes v1.37.0 fixture also passed the restricted role, credential rotation, deployment restart, network policy and independent restore checks. The first prerequisite attempt saw an HTTP 502 immediately after an intentional API restart. Bounded polling now covers that transition in the restart check. The worker interruption still requires authenticated API access during the outage. [Helm qualification](../enterprise/local-qualification.md) ? [Kubernetes evidence](evidence/campaign-kubernetes-single-node.json)

## Compatibility and readiness

The previous and rebuilt application each used their own import tree against the same restricted PostgreSQL database after migration 036. Both read the authorized tenant and found zero rows in a foreign scope. Existing migration checksums stayed unchanged. Rolling read compatibility applies to the unenrolled database. A recovery cutover still requires external fencing of versions that predate the recovery gate. [Rolling version evidence](evidence/campaign-rolling-version.json)

| Profile | Qualification |
| --- | --- |
| Local evaluation | Documented developer, packaged and owned Compose profiles covered by this campaign. |
| Supervised enterprise evaluation | Qualified for the demonstrated controlled invoice, reviewed protocols, independent evidence and bounded owned failure fixtures. |
| Production self-hosting | Unqualified. Physical failover, sustained pressure, deployed ingress and external provider controls require qualification. |
| Managed SaaS | Unqualified. Production tenant transfer, fleet recovery, protected custody and live integrations require qualification. |
| Hosted hostile-code execution | Disabled. MCP Tasks remains disabled. |

## GitHub delivery

The release-hardening branch and its open pull request retain their pre-campaign head. The enterprise branch has a validation-only trigger. The approved checkpoint was published after inspecting outgoing history and workflow triggers. Its workflow was rejected before job execution because it referenced the service metadata in the wrong context. The successor moved that binding to a step. The generic matrix also needed the enterprise dependencies for test collection, the distribution metadata contract needed to recognize the optional AWS extra, and the Enterprise and core Studio jobs needed the new test to import Node's process module. The Enterprise showcase also needed Chromium. Failed runs remain in the qualification record. [GitHub Actions contexts](https://docs.github.com/en/actions/reference/workflows-and-actions/contexts)

The [qualification manifest](evidence/dispatch-campaign-qualification.json) records the original attempts, frozen application SHA, exact fixture inputs and artifacts.

The provenance job uses a repository identity gate, then attests the audited wheel, source distribution, VSIX, build inputs and digest inventory from the same run. It has a job-scoped identity token and attestation permission. Verification checks the source digest, branch, signer workflow, hosted runner and each artifact digest before running the existing fresh-environment wheel smoke test and a new wheel-only enterprise deployment. The second check starts an owned PostgreSQL process, migrates it twice, verifies the restricted role, rejects anonymous access and checks authenticated tenant audit evidence. Install PostgreSQL 16?18 and expose `initdb` and `pg_ctl` on PATH before running it. [GitHub provenance](https://docs.github.com/en/actions/concepts/security/artifact-attestations) · [SLSA verification](https://slsa.dev/spec/v1.2/verifying-artifacts)

```powershell
python -m scripts.verify_enterprise_candidate --run <exact-run-id> --commit <full-pushed-sha> --output .tmp/verified-enterprise-candidate
```
