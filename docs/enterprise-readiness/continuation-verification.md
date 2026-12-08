# Syndra Enterprise continuation verification

Application, Studio and contract source revision `02bedd7960c7e8506797aadbec2d4a0caff1df21` on `feature/syndra-enterprise-20261120`. The production campaign records the newer application revision. [Production campaign](production-campaign.md) ? [Previous platform verification](platform-verification.md)

## Implementation matrix

| Area | Verified behavior | Source and test evidence |
| --- | --- | --- |
| Governed workflow writes | A workload binds an exact counter action and fingerprint to a versioned workflow step. The worker checks the live action permit, credential, workflow approval, deadline and lease. One PostgreSQL transaction records the permit, conditional write, recovery outbox and workflow effect marker. Independent observation verifies the result. A new worker recovered a committed write after the first process exited and advanced the dependent step. A stale lease could neither write nor settle. | [Workflow guide](../enterprise/workflows.md) · [Runtime](../../agentbus/enterprise/runtime/store.py) · [PostgreSQL tests](../../tests/enterprise/test_workflow_counter.py) |
| Project and environment access | One principal can hold multiple project-wide and exact environment grants. Agent reads, credential rotation and approval validity use the union of the exact grants. SCIM reactivation preserves restrictions and requires a new session. The legacy single-grant API remains supported. The browser fixture verified inherited access, exact scope and the actions available to the scoped developer. | [Project access guide](../enterprise/project-access.md) · [Access implementation](../../agentbus/enterprise/scopes.py) · [Authorization tests](../../tests/enterprise/test_multi_project_access.py) |
| A2A streaming | An independent SDK exercised A2A 1.0 streaming send and subscriptions. Streams report durable job transitions in order. Live credential and task ownership checks apply during polling. A client disconnect leaves the accepted task available for later retrieval, and subscriptions have bounded retention and duration. | [A2A guide](../enterprise/a2a.md) · [Server](../../agentbus/enterprise/a2a_inbound.py) · [SDK interoperability tests](../../tests/enterprise/test_a2a_inbound.py) |
| Database transaction scope | One PostgreSQL call sets the tenant, search path, statement timeout and lock timeout. Tests verified connection reuse, savepoint rollback, row isolation, restricted role behavior and both timeouts. | [Database transaction setup](../../agentbus/enterprise/db.py) · [PostgreSQL tests](../../tests/enterprise/test_transaction_scope.py) |
| Migration readiness | The API, runtime and SIEM workers check the bundled migration names and checksums. The service role can read the ledger. Tests verified readiness returns HTTP 503 for a missing or changed checksum and process startup rejects an incomplete schema. Additional ledger entries support a compatible binary rollback. | [Deployment guide](../enterprise/README.md) · [Readiness migration](../../agentbus/enterprise/migrations/024_schema_readiness.sql) · [Readiness test](../../tests/enterprise/test_schema_readiness.py) |

The OpenAPI contract has 99 paths, up from 98. Every previous path and method is present. [OpenAPI document](../../protocol/syndra-enterprise-v1.openapi.json)

## Compatibility and integration

| Qualification | Result |
| --- | --- |
| Native Windows | 2,202 passed, 13 skipped |
| Native Linux | 2,179 passed, 36 skipped |
| Enterprise with PostgreSQL 18 | 108 passed against a fresh loopback server with a restricted application role. |
| Studio | 229 passed. Lint, type check and Enterprise build passed. |
| VS Code | 104 passed. Electron integration, all five fresh-profile stages, and the VSIX audit passed. |
| Python distribution | Two archive builds passed the reproducibility comparison. An installed wheel passed offline verification from a fresh virtual environment. |
| Installed-wheel browser | Edge passed desktop and mobile first launch, keyboard navigation, offline registration recovery, and the local calculator workflow. The fixture used the documented `ide` extra after the base-wheel launch exited without the optional control-plane dependencies. |
| Local Linux WebAssembly | 13 passed, with one Windows-only skip. The process used the bounded local Wasm provider in a disposable container with networking disabled. |
| Exact-source Compose | The normal SDK registered a workload, obtained exact approval for a counter action, ran it through a worker and independently verified the effect and receipt. Browser qualification also covered approvals, evidence, administration and two identities reviewing a workflow. Backup and restore matched six organization audit heads. |
| Exact-source identity | Local Keycloak and Edge verified OIDC PKCE, signed brokered SAML, and logout. Both API and Studio image labels matched the application source revision. |
| Exact-source Kubernetes | One-node Minikube with Calico applied 23 migrations. Two API replicas and two default workers recovered and rolled, and a second worker pool started. Network policies blocked unauthorized ingress and egress. Credential rotation rejected the old database password. Backup and restore matched the organization audit head. |
| Source and dependencies | The static release check, distribution and VSIX audits and the Python and npm dependency audits reported zero findings in the inspected scope. The Python inventory excluded the editable workspace package. |

The first Kubernetes attempts encountered stale pod readiness after restarting the node and a fixture process that exited with code 137. The successful run used the updated harness, which waits for a current pod IP and a successful PostgreSQL connection. The cluster reported zero runtime classes. Multi-node failure, production ingress, TLS and provider integrations require qualification on the target installation. [Kubernetes harness](../../scripts/enterprise_kubernetes_acceptance.py)

The PostgreSQL integration includes the new access rules, credential revocation, SCIM and browser identity tests. The initial Keycloak rerun hit a Windows-reserved TCP port. Moving the fixture's loopback database mapping allowed both identity journeys to pass. Customer identity providers have their own qualification requirements. [Identity harness](../../scripts/enterprise_identity_acceptance.py)

## Performance

The controlled comparison alternated the original and batched PostgreSQL transaction setup in four passes on the same two local API instances and two tenants. Each pass sent three waves of 100 concurrent security-read and policy-evaluation requests. All 1,200 requests succeeded. Mean pass throughput rose from 179.85 to 211.09 requests/s, a 17.4% improvement. Median sequential scoped-transaction latency moved from 4.71–4.99 ms to 2.64–2.69 ms. The comparison measures those two operations. [Mixed-load reproduction commands](../enterprise/local-qualification.md)

The first exact-source gateway regression shared the machine with build and deployment jobs. Its 100-client phase completed 263 of 300 requests. The other 37 returned HTTP 503 during completion, with 18 pool timeouts and 19 statement cancellations. The quieter Docker PostgreSQL rerun completed all 300 at 22.27 requests/s with a p99 of 5.01 seconds. The Docker database became unavailable later in that suite. The complete native PostgreSQL 18 run passed all 300 requests at 25.33 requests/s with a p99 of 3.97 seconds. These are short gateway tests.

The exact-source mixed workload used two tenants, two MCP peers, policy, approvals, workflow and telemetry traffic. A journey can issue several HTTP requests. Throughput uses elapsed time including the drain.

| Clients | Scheduled duration | Successful journeys | Successes/s | Successful p50 / p95 / p99 | Intentional refusals | Other failures |
| --- | --- | --- | --- | --- | --- | --- |
| 10 | 60 minutes | 93,873 | 26.07 | 0.062 / 0.547 / 0.641 s | 0 | 1 |
| 100 | 30 minutes | 33,639 | 18.65 | 3.953 / 19.157 / 23.141 s | 967 | 427 |
| 1,000 | 60 seconds | 1,342 | 19.31 | 6.672 / 17.828 / 22.532 s | 9,298 | 434 |

At 10 clients the planned peer interruption caused one HTTP 502. The peer returned a successful journey 0.36 seconds after restart. The database grew by 225.8 MB and added 215,927 audit events. PostgreSQL samples showed up to 18 sessions, four lock waits and a 614 MB working set. One resource sample failed to collect. The request counters recorded the complete run.

At 100 clients the 427 other failures included 69 HTTP 502 or 503 responses, six read timeouts and 352 workflow journeys that reached the client deadline. The peer returned a successful journey 0.80 seconds after restart. The database grew by 85.5 MB and added 77,539 audit events. PostgreSQL samples showed up to 16 sessions, 11 lock waits and a 549 MB working set.

At 1,000 clients all 434 other failures were transport timeouts. The peer returned a successful journey 5.69 seconds after restart. The database grew by 4.1 MB. PostgreSQL samples showed up to 15 sessions, 9 lock waits and a 296 MB working set.

The 100-client rerun delivered 18.65 successful journeys/s versus 12.16 during the earlier campaign. Its p99 was 23.14 seconds versus 19.66 seconds. The earlier high-concurrency phases overlapped with other workstation qualification activity. The high-concurrency results remain outside production capacity qualification. The evidence records per-tenant and per-operation results, CPU and memory peaks, block I/O, database contention, telemetry counts and peer interruption events. [Previous sustained-load results](platform-verification.md#mixed-load-results)

The [machine-readable matrix](evidence/continuation-coverage.json) records tested paths, source Git objects, API routes, JUnit results and fixture evidence.

## Readiness

| Profile | Decision |
| --- | --- |
| Local developer preview | Qualified for the tested Compose workflow, controlled connectors and Studio actions. |
| Self-hosted enterprise | Supervised evaluation only. Production requires qualification on the intended customer deployment. |
| Managed SaaS | Blocked pending authorized infrastructure, independent security review, protected key custody and retention, production billing and multi-node reliability. |
| Hosted hostile-code execution | Disabled. The bounded local Wasm qualification covers its fixed ABI. This host has no reviewed containment runtime for arbitrary hostile jobs. |

The demonstrated write workflow covers the built-in PostgreSQL counter. General connector effects, provider-backed monetary model budgets, MCP task extensions and subscription profiles, customer identity and SIEM interoperability, and independently protected audit anchoring remain open.
