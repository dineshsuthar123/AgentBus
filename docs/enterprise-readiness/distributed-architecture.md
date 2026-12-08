# Syndra Enterprise distributed architecture

The reference application is `fb1d93e81e063d08e3b8f066e1b33eb0954b4012`, with qualification at `a6bcf6c2ff2de46d046a8770bc1a13b734ad9754`. The architecture campaign preserves all 111 OpenAPI paths and the 28 historical migration files. The release application is `3ce868e8d0b8ca62d9ad964f7654297e3ae54911`. Migrations 032, 033 and 035 add a dispatch authority boundary, an independently witnessed audit index, and exact model-workflow bindings. [Research and decisions](distributed-architecture-research.md) · [Previous qualification](production-campaign.md)

## Authority, evidence, and placement

| Area | Integrated behavior | Qualification boundary |
| --- | --- | --- |
| Dispatch and policy revisions | Compatible action creation, dispatch authorization, and settlement paths take a shared authority lock and narrow locks for the exact state they change. Revocation, policy publication and lockdown retain a conflicting authority transition. A separate migration-supported epoch binds verified external intents to the applicable lockdown state. Mandatory v1 audit events still commit with the protected mutation. | A warmed old API process reused its prepared statement across migration 032. An undispatched legacy intent failed closed, a committed marker survived, and an expired epoch could not authorize a new marker. Some counter, administrative, and workflow operations retain the coarse lock. [Authority protocol](../enterprise/authority-kernel.md) · [Authority tests and upgrade evidence](evidence/authority-architecture.json) |
| Exact permits and reservations | Action identity, resource, operation, fingerprint, approval state, authority and expiry govern permit consumption. Local monetary reservations remain attached to exact pricing and request state. An uncertain provider result holds capacity until independently settled. | The isolated budget benchmark accepted all 1,536 balanced spends. Central accounting measured about 2,602 operations/s at 50.12 ms p99. Static four-shard escrow measured about 5,693 operations/s at 14.37 ms p99. A skewed run stranded 1,152 rights and refused 1,536 requests. Cross-cell transfer, expiry, and unresolved spending still require qualification before enabling production escrow. [Reservation results](evidence/authority-architecture.json) |
| Versioned audit and archive | The v2 worker indexes a complete committed v1 prefix in a partitioned proof store, builds RFC 9162-shaped inclusion and consistency proofs, verifies the separate HTTPS witness, and checks a content-addressed archive before advancing retirement. Studio shows published size and pending age for the authenticated enrolled tenant. | A separate witness process exercised signing, key rotation, fork rejection, and rollback against a trusted floor. A killed worker recovered remote publication without losing source events. V1 sequencing remains synchronous. File custody, production immutable storage and enrollment after prior retirement remain scoped limits. [Audit checkpoint contract](../enterprise/audit-checkpoints.md) |
| Cell deployment | A static, default-deny router sends a tenant-qualified host to an independently deployed cell. Each cell owns its data, authority, quotas, worker pools and Studio, and validates its own credentials. There is no global transaction or request-time placement store. | A two-cell fixture rejected cross-cell credentials and unknown hosts. During an east burst, east returned 13 successful responses and 115 explicit refusals, accepted lockdown, and west served all 16 identity probes. West stayed healthy during the east shutdown. East restarted with its lockdown and scaled to two API and two worker replicas while west stayed at one of each. [Cell deployment](../enterprise/cells.md) · [Two-cell results](evidence/architecture-cells.json) |
| Admission | The opt-in fixed and adaptive modes use early bounded shedding and enforce tenant fairness after authentication. Selected control routes have a separate ingress allowance and a reserved restricted-role SQL pool within the original connection budget. Existing MCP connector bulkheads and upstream circuits stay in place. | The saturated SQL pool test still admitted readiness and lockdown through the reserved connections. Direct contention on the protected database rows can delay control requests. A2A cancellation shares its RPC transport's execution lane. [Admission controls](../enterprise/admission.md) |
| Durable execution | The native workflow engine remains the sole authority. It uses fenced claims, durable state, optional notification hints with polling fallback, and independently settled external effects. The local Git connector adds conditional verified branch advancement against an owned bare repository. | A real worker crash at the Git boundary recovered from refs recording the operation and pinned commit. The separate Temporal comparison recovered after 15.041 seconds and attempted the target twice. Its target idempotency rule produced only one effect. The native reference reconciled after a process exit without redispatch. [Git connector](../enterprise/git-connector.md) · [Temporal comparison](architecture-temporal-evaluation.md) |
| Declarative policy | Cedar 4.15.0 agreed with the native evaluator on 640 generated allow/deny decisions across 40 policy sets, including 71 overlapping allow/deny cases. Native policies continue to express exact staged approvals and independent verification obligations. | The differential scope covers agent, operation, resource prefix, project, environment and current capability inputs. It excludes policy obligations and transactional authority. [Cedar evidence](evidence/architecture-cedar.json) |
| Executable invariants | Six TLA+ models cover authority, single-use approval, reservation and settlement, worker fences, external recovery and audit checkpoints. TLC explored 60,203 states and preserved counterexamples for 18 deliberate faults. | The model cases are bounded and abstract storage and network behavior. The separate native correspondence suite passed 27 cases. [Models and correspondence](architecture-formal.md) |

## Workload reproduction

The architecture benchmark uses the previous campaign's mixed operation cycle, client pacing, two tenants, two independent MCP peers and PostgreSQL 17.9. See each cohort for its seed provenance. Trials use separate clones of the same seed. The driver records every result, including intentional refusal, local driver misses and other failures. The report adds p99.9, WAL delta, sampled CPU and memory, per-tenant results, and classified statement totals. Statement totals include query execution and lock waits. They cover the 24 most expensive exported statements in each arm.

Run from the enterprise worktree with the exact application and Studio images and a pinned peer image. Create or restore the disposable benchmark seed first. Build candidate images against unchanged dependencies when evaluating a code variant. Use the same hardware and image tags for each relevant repeat.

```powershell
& scripts/enterprise_architecture_benchmark.ps1 -ServiceImage syndra-enterprise-service:arch-exact-matched-baseline -StudioImage syndra-enterprise-studio:arch-exact-matched-baseline -PeerImage syndra-enterprise-service:arch-runtime-matched-baseline -Label baseline-repeat -SeedDatabase arch_seed_dec3 -ArrivalRates @(20,25,35) -ClosedSeconds 60 -OpenSeconds 45
python -m scripts.enterprise_architecture_evidence .tmp/architecture-bench --output .tmp/architecture-evidence.json
```

Use `-AdditionalOverride deploy/compose/workflow-wake.override.yaml` to study the existing optional worker notification path. Use `-AdditionalOverride deploy/compose/admission.override.yaml` with `SYNDRA_ENTERPRISE_ADMISSION=fixed` or `adaptive` for the admission variants. The December fixture used a fresh database called `arch_seed_dec3` with `pg_stat_statements` installed in the dedicated load project. To reconstruct the source-matched reference, use the candidate dependency image as the parent, replace its complete `/app/agentbus` and `/app/syndra` directories with a Git archive of the reference revision, and build the reference Studio from that archive. Verify the imported source inventory, migration count and Python package list before collecting data. Scale API and worker replicas explicitly with `-ApiReplicas` and `-WorkerReplicas` so the changed resource allocation is recorded. The two-cell fixture separately verifies operational isolation. [Benchmark driver](../../scripts/enterprise_mixed_load.py) · [Local fixture](../enterprise/local-qualification.md)

## Measured variants

These trials used the earlier pinned images and seed before those Docker artifacts became unavailable on December 3. Every arm began from its own database clone. The two 90-second closed-loop trials used 100 clients with 250 ms idle time and retained all outcomes. The initial baseline shared the host with some development checks. A later baseline repeat and all variant measurements are preserved separately.

| Arm | Mean successful journeys/s | Trial p99 range | Other failures across both trials |
| --- | ---: | ---: | ---: |
| Initial baseline | 14.592 | 23.875 to 24.109 s | 98 |
| Baseline repeat | 17.928 | 20.750 to 24.203 s | 67 |
| Shared authority | 15.311 | 22.047 to 23.328 s | 186 |
| Optional worker notifications | 20.353 | 20.765 to 24.172 s | 23 |
| Fixed admission | 23.792 | 5.110 to 5.500 s | 0 |
| Adaptive admission | 25.688 | 4.391 to 5.125 s | 0 |

Fixed admission refused 9,015 journeys across the two closed-loop trials. Adaptive admission refused 7,661. These refusals remain in the offered workload and have their own latency distributions. Mean successful throughput and a range of trial p99 values describe separate statistics. The 37.30 successful journeys/s target was unmet.

The baseline repeat completed all 1,200 arrivals at 20/s with 937 ms successful p99. Worker notifications completed all 1,500 arrivals at 25/s with 689 ms p99. Fixed admission completed all 1,500 at 25/s with 592 ms p99. Adaptive admission at 35/s completed 1,967 with 133 refusals, 716 ms successful p99 and zero other failures. The highest entirely successful rate observed in these short single-API sweeps was 25/s. The December comparison below measured the integrated and replicated profiles on a reconstructed fixture. [Full outcomes, timing and WAL data](evidence/architecture-benchmarks.json)

The shared-authority arm recorded more workflow timeouts and a slower open-loop profile. Its exclusive organization wait still dominated total statement duration. The narrow locks and epoch strengthen the explicit authority contract, while the measurements leave the throughput benefit unestablished. The synchronous historical audit order, hard tenant accounting and remaining coarse paths continue to coordinate.

## December controlled comparison

The December A, F and G trials used fresh clones of the same disposable PostgreSQL 17.9 seed and the same pinned local MCP peer, mixed operation cycle and workload driver. Each case ran two 60-second closed-loop repetitions at 100 clients and 250 ms think time and 45-second open-loop runs targeting 20, 25 and 35 arrivals/s. The original seeded dataset had become unavailable. The archived November measurements retain those outcomes and use a separate cohort.

The baseline image imports all 463 archived Python source and data files and all 28 reference migrations. Source digests matched the archived tree and the baseline and candidate inventories matched across 43 installed Python entries on Python 3.12.16. The two earlier December Docker overlays retained newer migrations and are excluded from these comparisons. F and G tested `b69e22be464a3242d19ac44543126bd71aaf2872`. The runtime qualification application `49e38daaf9ec894728f95acdada5fd0fbef99d10` includes the subsequent local model-dispatch deadline accounting correction. This workload exercises MCP, control reads, policy, the PostgreSQL counter and a digest workflow, with the model workflow gate off.

F and G enabled adaptive admission and the optional PostgreSQL workflow wake signal. The witness remained outside these arms and was measured in test C. A used the baseline ingress configuration. G doubled the combined API and worker caps from 2 vCPU and 1 GiB to 4 vCPU and 2 GiB. Admission limits apply per API process. PostgreSQL and Studio used the same resource limits across the arms.

| 100-client arm | Mean successful/s | Successful p99 across runs | Refusals | Driver misses | Other failures |
| --- | ---: | ---: | ---: | ---: | ---: |
| A. Reference | 19.412 | 22.454 to 22.594 s | 223 | 0 | 26 |
| F. Integrated one API, one worker | 19.124 | 5.297 to 5.515 s | 4,566 | 0 | 0 |
| G. Integrated two APIs, two workers | 40.959 | 4.625 to 5.766 s | 5,133 | 0 | 0 |

G met both 100-client targets in 1 of the two repetitions. The targets are 37.30 successful journeys/s and 4.63 seconds p99. Every explicit refusal remains counted against the offered load.
F brought successful p99 below six seconds in both repetitions and kept unexpected failures at zero. It also refused thousands of journeys, and its mean successful throughput fell slightly from A.

| Open-loop arm | Arrivals/s | Successful / offered | Successful p99 | Refusals | Driver misses | Other failures |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| A. Reference | 20 | 900 / 900 | 784 ms | 0 | 0 | 0 |
| A. Reference | 25 | 1,125 / 1,125 | 1,725 ms | 0 | 0 | 0 |
| A. Reference | 35 | 1,208 / 1,575 | 8,084 ms | 96 | 271 | 0 |
| F. Integrated one API, one worker | 20 | 887 / 900 | 1,191 ms | 13 | 0 | 0 |
| F. Integrated one API, one worker | 25 | 1,057 / 1,125 | 1,213 ms | 68 | 0 | 0 |
| F. Integrated one API, one worker | 35 | 766 / 1,575 | 2,639 ms | 809 | 0 | 0 |
| G. Integrated two APIs, two workers | 20 | 900 / 900 | 590 ms | 0 | 0 | 0 |
| G. Integrated two APIs, two workers | 25 | 1,125 / 1,125 | 569 ms | 0 | 0 | 0 |
| G. Integrated two APIs, two workers | 35 | 1,560 / 1,575 | 1,078 ms | 15 | 0 | 0 |

The runtime qualification application completed 7,500 of 7,500 offered journeys while running two API and two worker replicas for five minutes at 25/s. Successful p99 was 551 ms and there were 0 explicit refusals, 0 driver misses and 0 other failures.

The highest fully served tested offer rate was 25 arrivals/s in the short sweep. The intervals listed here establish the observed local envelope. Long sustained load and a production availability objective require further evidence.

The JSON reports retain every outcome, percentile through p99.9, refusal latency, per-tenant outcomes, container CPU and memory samples, PostgreSQL and WAL growth, and the sampled number of sessions waiting on locks. The diagnostics give time spent in PostgreSQL lock waits logged above the 150 ms threshold and elapsed time from durable workflow job creation to its first claim audit event. This workflow measurement includes prerequisite time and audit append delay. Full transaction-time distributions for the mixed workload remain unmeasured. Test C records separate measured application commit and witness lag distributions.

[Complete benchmark results](evidence/architecture-benchmarks.json) · [Benchmark provenance and diagnostics](evidence/architecture-benchmark-diagnostics.json)

## Independently observed connector and protocol results

| Profile | Verified scope | Deployment conditions |
| --- | --- | --- |
| Git and GitHub | Git performed a compare-and-swap branch update in an owned SHA-256 repository. GitHub consumed an exact reviewed HEAD and one text blob. The observer verified the commit message, parent, complete tree and blob separately from the writer. A changed HEAD refused the write, and reconciliation observed a delayed commit without replay. | Git uses the reviewed local bare-repository profile. GitHub used an owned over-the-wire fixture with separate synthetic identities. Hosted branch rules and automation require qualification in the operator's repository. [Git operations](../enterprise/git-connector.md) · [GitHub operations](../enterprise/github-connector.md) |
| Kubernetes | An exact Deployment UID and resource version guard the replica change. An independent read verifies the operation marker and available replicas. A namespace-scoped Minikube run observed scale-up and scale-down, rejected a stale patch, and enforced the reviewed RBAC scope. The PostgreSQL recovery cases include dropped acknowledgments and a rollout outside its deadline. | Qualify the target cluster's admission policy, identities and controllers before use. Exact rollout evidence is available for the owned single-node fixture. [Kubernetes connector](../enterprise/kubernetes-connector.md) · [Live target evidence](evidence/architecture-kube-effects.json) |
| A2A and MCP | The official A2A SDK fixture exercised governed outbound streamed send and task subscription with a separate scoped peer identity. The existing independent MCP 2.3.0 fixture qualified reviewed Streamable HTTP resource subscriptions under live policy and credential checks. | A2A evidence records the received event digest and termination status. MCP Tasks, unsupported subscriptions and replay remain disabled. [A2A exchange](../enterprise/a2a.md) · [MCP gateway](../enterprise/gateway.md) |
| Model-backed workflows | A fenced job consumes one existing request reservation with the exact registered model and private prompt digest. The worker atomically commits its dispatch marker and the budget transition, then calls the provider. Direct and workflow races resulted in one dispatch. A missing outcome preserves the hold for independent broker reconciliation. | Opt in after migration 035 and a coordinated upgrade. The dedicated worker reads a tenant-scoped private prompt file. A loopback exercise covered process loss on both sides of the provider response boundary. [Model workflow configuration](../enterprise/model-governance.md) |
| Separate signing and archive | Comparative test C committed all 192 operations at 24/s in each arm. Application commit p99 was 4.411 ms with indexing off and 4.341 ms with indexing on. The indexed arm published all 192 events after a 5.055-second HTTPS witness outage. Publication p99 including the outage was 5.113 seconds. | The archive added 109,048 bytes and PostgreSQL added 122,880 bytes. This experiment uses a separate native PostgreSQL workload. Mandatory v1 append stayed in each application transaction. [Audit benchmark and outage](evidence/architecture-audit-checkpoints.json) |
| Identity, SIEM and billing | The prior application qualification includes Keycloak OIDC and SAML, signed SIEM export, and the Stripe sandbox webhook projections for invoices, refunds and cancellation. The native suite preserves current tenancy and evidence checks. | Customer directories, collector interoperability and live merchant settlement require deployment-specific qualification. [Prior integration evidence](production-campaign.md) |

## Release qualification

The deployment and general platform qualification used runtime commit `49e38daaf9ec894728f95acdada5fd0fbef99d10`. The release commits after it update only the Studio and VS Code build dependencies and one SSE test. The final application `3ce868e8d0b8ca62d9ad964f7654297e3ae54911` rebuilt both images and the software distributions. The final Studio and proxy files matched across 33 checked paths. The rebuilt API image's 968 application and 2,704 installed Python files matched the runtime qualification image after excluding generated bytecode caches. The interpreter also matched. The patched Node dependency trees returned zero findings in the two npm audits. The report retains the original advisory findings and retry outcomes. [Upstream cross-spawn advisory](https://github.com/advisories/GHSA-w3gc-668g-rf8f) · [Exact-source qualification](evidence/architecture-qualification.json)

| Gate | Observed result |
| --- | --- |
| Native Windows | 2,207 passed, 13 skipped |
| Native Linux | 2,184 passed, 36 skipped |
| Enterprise restricted PostgreSQL | 178 passed |
| Linux fixed WebAssembly profile | 13 passed, 1 skipped |
| Installed wheel in Edge | 1 passed |
| Enterprise Studio | 232 passed |
| VS Code extension unit tests | 104 passed |
| Compose, browser and restore | Local gateway, browser, restart and audit-head restore checks passed. |
| Kubernetes deployment | The runtime qualification images passed network policy, restricted database, replica recovery and audit-head restore in single-node Minikube. |
| Kubernetes worker node recovery | The API stayed available and the queued job succeeded once in 58.95 seconds after the worker node stopped. The same PostgreSQL pod stayed online. [Executable node recovery fixture](../../scripts/enterprise_kubernetes_worker_recovery.py) |
| Cell isolation | Both cells passed the routing, pressure, east shutdown and recovery fixture on the exact application. |
| Keycloak OIDC | The browser completed sign-in and logout. |
| Keycloak SAML | The browser completed the federated SAML round trip and logout. |

Package, frontend, identity, deployment and dependency audit command results are recorded alongside the fixture and test artifact checksums. [Exact-source qualification](evidence/architecture-qualification.json)

## Readiness decisions

| Environment | Decision |
| --- | --- |
| Local evaluation | Qualified for the documented developer, packaged desktop, and disposable Compose profiles. |
| Supervised enterprise evaluation | Qualified for the demonstrated controls, protocols and independently observed effects in owned fixtures. The measured capacity, approved connector scope, signing custody and provider boundaries apply. |
| Production self-hosting | Unqualified. The two 100-client trials did not both meet the latency and throughput targets. Verified database failover, production TLS ingress and disaster recovery remain open. |
| Managed multi-tenant SaaS | Unqualified. Runtime routing works for static ownership. Production tenant transfer and fleet recovery, protected signing custody, immutable storage, customer integrations and live merchant settlement remain open. |
| Hostile-code execution | Disabled. The fixed WebAssembly and local container profiles delimit the demonstrated isolation scope. |

The two-node recovery fixture interrupted a worker node on one workstation. Customer clusters, external identity and SIEM providers, hosted GitHub and live model providers need their own acceptance evidence. MCP Tasks remains outside the qualified protocol profile. [MCP Python SDK capability tracking](https://github.com/modelcontextprotocol/python-sdk/blob/main/ROADMAP.md)
