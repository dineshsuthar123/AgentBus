# Syndra Enterprise platform verification

The continuation campaign records later changes and verifies a newer application revision. [Continuation verification](continuation-verification.md)

The implementation is on `feature/syndra-enterprise-20261120`. The branch started this campaign at `b5577f8b6e02fcec10ac62eb4a25b32b775b69fb`. The baseline inventory contains 194 changed paths against release-hardening commit `a6bf56ea14fe8343c5c9a3d0824161bfea0bb5bf`. The earlier [coverage report](evidence/completion-coverage.json) records the starting test and Git evidence.

The sustained-load images came from `91afc4831c825f784645bc9bf95a7c4bffcf417c`. The final implementation source is `cd66fd7dff112e7769687f69c51a62ec0c83b519`. The load profile uses integer digest documents. The later revision also preserves canonical fractional and exponent representations across workflow definition storage. Its independent integration tests verify both round-trip inputs and successful worker execution.

## Implementation matrix

| Scope | Verified behavior | Qualification boundary |
| --- | --- | --- |
| Distributed workflow execution | Versioned graphs, bounded queue admission, named pools, exact approval, lease fencing, recovery in separate worker processes, deadlines, requester revalidation, cancellation, and trace context. [Workflow API](../../agentbus/enterprise/runtime/workflows.py) · [Runtime tests](../../tests/enterprise/test_workflows.py) | Two deterministic digest handlers are supported. Monetary model budgets and arbitrary workflow handlers require separate qualification. |
| WebAssembly isolation | The local provider launches a fresh process with a fixed integer ABI and enforces import, fuel, memory, deadline, and output restrictions. [Implementation and platform results](../enterprise/wasm-isolation.md) | The host has no qualified containment boundary for a compromised native engine. Hosted hostile-code execution is disabled. |
| MCP gateway | MCP 2026-07-28 HTTP and the negotiated stdio bridge, independent Python and TypeScript clients, reviewed schemas, PostgreSQL quotas across replicas, overload rejection, circuit recovery, and bounded live progress with disconnect reconciliation. [Gateway guide](../enterprise/gateway.md) · [Progress tests](../../tests/enterprise/test_gateway_progress.py) | The supported gateway profile excludes task extensions, subscriptions, multi-round-trip input, and legacy stateful HTTP. |
| A2A | A2A 1.0 signed or scoped bearer identity, owned digest tasks, polling, listing and cancellation, and governed outbound task reads and cancellation against a pinned peer. A separate official SDK client exercises normal server wiring. [A2A adapter](../enterprise/a2a.md) · [Interoperability tests](../../tests/enterprise/test_a2a_inbound.py) | The inbound handler exposes a fixed digest skill. General inbound agent execution and stream subscriptions remain unqualified. |
| Identity and delegated access | Bounded signing-key refresh, cookie session expiry and revocation, local OIDC PKCE and signed SAML, SCIM race checks, scoped credential rotation and immediate rejection of revoked workload tokens. [Identity source](../../agentbus/enterprise/jwks.py) · [Workload credential tests](../../tests/enterprise/test_workload_credentials.py) | Human scope assignments cover one project and optionally one environment. Customer directory interoperability, deeper inheritance and step-up controls require additional work. |
| Security operations and audit | A transactional SIEM push outbox, fenced delivery attempts, replay of dead letters, one-winner escalation, incident action provenance, legal holds, and verifiable audit exports. [SIEM source](../../agentbus/enterprise/siem_delivery.py) · [Incident tests](../../tests/enterprise/test_alert_escalation.py) | Collectors need idempotent receipt handling. Protected key custody, external retention, customer collector qualification and compliance certification require independent deployment evidence. |
| Commercial controls | Evaluation and business seat enforcement across native and SCIM writers, plan limits, expiry, UTC dispatch metering, closed-period invoices, and repeatable local settlement using synthetic payments. [Commercial source](../../agentbus/enterprise/commercial.py) · [Commercial tests](../../tests/enterprise/test_commercial_billing.py) | Live payment collection, tax, refunds, negotiated pricing, and monetary model spend caps remain open. |
| Studio | Browser proof covers exact workflow approval across two identities, verified results, an incident reopened from its canonical escalation, and existing registry, approval, audit, and organization views. Focused tests cover SIEM administration, metering, and workload credential controls. [Studio source](../../studio/src/enterprise) | Deployment-specific IdP, SIEM collector, and billing-provider setup belongs to the operator. |
| Deployment | Local Compose, Helm, a real one-node Calico cluster, 19 migrations, an API rolling restart with two replicas, two default workers plus a second pool, network restrictions, PostgreSQL credential rotation, and audit-head restoration. [Acceptance harness](../../scripts/enterprise_kubernetes_acceptance.py) | Multi-node failure, production ingress and TLS, customer IdP egress, SIEM egress, cloud key custody and operational controls require qualification on the intended installation. |

The initial parallel campaign exposed an expired Wasm launch edge case and a source-scanner false positive. The provider checks its deadline before binding a newly launched process to a Windows Job Object. The Kubernetes harness imports the cryptographic generator directly and the original source scanner passes. Two qualification fixes give the installed-wheel evaluation its own pytest interpreter and give the injected HTTP 500 check a fresh connection for rollback verification.

## Qualification evidence

The native regression suites passed 2,202 tests on Windows with 13 skipped, and 2,179 tests on Linux with 36 skipped. The final source passed 97 enterprise cases with real PostgreSQL, 227 Studio cases, and 104 VS Code unit cases. The standalone Linux Wasm suite passed 13 cases with one Windows-only skip. The VS Code Electron integration and all five fresh-profile stages passed.

The generated OpenAPI contract grew from 75 to 98 paths and retained every prior path and method. The final installed wheel passed the offline evaluation from a new environment. Two builds passed the distribution reproducibility comparison. The source, distribution, VSIX, Python dependency, and two npm dependency audits reported zero findings in their inspected scope.

The final source passed the browser and restore journey on Compose, matching six organization audit heads. The exact-source Kubernetes rerun passed 19 migrations, a two-replica API rollout, recovery of a queued job across worker restarts, blocked unauthorized ingress and egress, database role credential rotation, and backup restoration. The local Keycloak journey separately verified OIDC PKCE and signed brokered SAML, including logout. The browser and identity results identify their image or source revisions in the evidence.

## Mixed-load results

The disposable Compose fixture ran two tenant workloads over two independent reviewed MCP peers. A journey may issue several HTTP requests. The API container had a one-CPU limit. The 100- and 1,000-client phases shared the workstation with other qualification activity. The hour-long phase ran after that activity.

| Clients | Scheduled duration | Successful journeys | Successes/s | Successful p50 / p95 / p99 | Intentional refusals | Other failures |
| --- | --- | --- | --- | --- | --- | --- |
| 10 | 60 minutes | 87,621 | 24.34 | 0.063 / 0.578 / 0.750 s | 0 | 1 |
| 100 | 30 minutes | 21,931 | 12.16 | 6.03 / 13.63 / 19.66 s | 2,478 | 1,529 |
| 1,000 | 60 seconds | 583 | 7.64 | 10.58 / 19.92 / 24.70 s | 5,708 | 680 |

At 10 clients, the PostgreSQL database grew by 209.7 MB and the audit chain added 201,543 events. The largest observed database working set was 378 MB. The collector reported 707,165 spans and 11,040 metric points. The restarted peer handled a successful request after 0.22 seconds, and the run recorded one HTTP 502.

At 100 clients, the PostgreSQL database grew by 53.7 MB and the audit chain added 52,166 events. Samples showed up to 15 database sessions and 11 lock waits. The API and database each reached approximately one CPU core. The restarted peer returned a successful gateway result after 1.64 seconds. The 1,000-client burst recovered after 9.34 seconds. Both high-concurrency profiles had HTTP or transport failures and remain unqualified for production capacity.

The [machine-generated platform evidence](evidence/platform-coverage.json) records exact revisions, fault classes and the supporting resource and integration data. [Reproduction commands](../enterprise/local-qualification.md)

## Release decisions

| Profile | Decision |
| --- | --- |
| Local developer preview | Suitable for the demonstrated Compose fixture and controlled connectors within the measured resource limits. |
| Self-hosted enterprise | Supervised evaluation only. Require customer deployment, failure, security and capacity qualification for a production installation. |
| Managed SaaS | Blocked pending authorized infrastructure, protected data and key controls, multi-node reliability, and independent review. |
| Hosted hostile-code execution | Disabled. The local WebAssembly reference provider is available for its bounded host verification profile. |
