# Syndra Enterprise qualification record

The distributed architecture campaign records the newer implementation and measured variants. [Distributed architecture](distributed-architecture.md) ? This file records the original preview. The production campaign records the latest application revision, qualification scope and readiness decisions. [Production campaign](production-campaign.md) ? [Prior continuation qualification](continuation-verification.md) · [Previous platform campaign](platform-verification.md) · [Starting-revision verification](completion.md)

Assessment date 2026-11-21. Branch `feature/syndra-enterprise-20261120`. The preview implementation and automated qualification source are in this worktree. The repository was evaluated from the local successor `d80bf65` to the directive baseline.

## A. Implemented subsystems

| Subsystem | Status | Source and demonstrated scope |
| --- | --- | --- |
| Separate enterprise service and database | IMPLEMENTED_AND_TESTED | `agentbus/enterprise/app.py`, `db.py` and migrations `001_control.sql` through `003_operations.sql`. FastAPI versioned entry points, host health, transactional schema migration, scoped service role, and distinct control-plane process |
| Organizations, identity and registry | PARTIAL | `auth.py`, `registry.py`, `scim.py`, and the bootstrap module. Owner/member roles, stable agent identities and revisions, capability registration, expiry and revocation, JWT and workload bindings, project/environment labels, and bounded SCIM Users lifecycle. Project-level memberships, browser SSO/PKCE, federation, relationship search and full directory administration remain open |
| Policy and approvals | PARTIAL | `policy.py`, `actions.py`, and Studio policy/approval views. Default deny, immutable policy versions, restore by republishing, active/draft simulation, exact resource/capability rules, stage- and role-specific approval, and single-use dispatch. OPA/Cedar comparison, contextual budgets, delegated approvals and step-up remain open |
| MCP | PARTIAL | `agentbus/enterprise/gateway/` and `gateway_binding.py`. MCP `2026-07-28` stateless HTTP, bounded JSON/SSE replies, reviewed connectors, tool/resource/prompt scope, pinned upstream, policy enforcement, and deliberate unverified outcomes for generic calls. Prior versions, stdio bridge, dynamic upstream discovery, longer-lived streaming requests and distributed quotas remain open |
| SDKs and framework adapters | PARTIAL | Python SDK and adapters, TypeScript client, plus Spring Boot and runnable examples. The examples use the actual gateway and API. A2A and generated typed SDK build/release remain open |
| Durable enterprise jobs | PARTIAL | `runtime/` and `002_runtime.sql`. Trusted digest job, fenced leases, retry and cancellation, concurrency limits, prioritized queue, and immutable terminal attempts. Enterprise tenancy is separate from the existing native planner and durable graph. Hosted model execution, custom workflow publication, artifact store, and resource/cost controls remain open |
| Hostile-code execution | UNSUPPORTED | The capability API disables this execution profile. A qualified boundary provider, cross-tenant cleanup, artifact limits, metadata isolation and adversarial containment evidence remain deployment gates |
| Verified actions | PARTIAL | Conditional PostgreSQL counter effects, independent reread, Git ref and controlled HTTP document observations, explicit conflict and uncertainty, and content-digest receipts. The existing purchase-access repair verifier remains on its own authority contract. Enterprise repair action integration, generalized side-effect reconciliation and protected signing keys remain open |
| Observability | PARTIAL | HTTP spans/metrics, policy, MCP, connector and verification spans, PostgreSQL-backed operational summaries and collector profile. Full GenAI, provider costs, queue-to-worker trace correlation, and long-term analytics remain open |
| Security operations | PARTIAL | Durable rule for repeated denials, alert acknowledgment, linked incident and audit history, agent disablement and credential revocation. Broader signal rules, SIEM destinations, escalation and lockdown workflows remain open |
| Audit and compliance | PARTIAL | Append-oriented chain, authorized bounded evidence export, and six versioned mappings with external assurance/manual review and applicability status. Retention, legal hold, independent signing and auditor review remain open |
| Studio and public site | PARTIAL | Separate enterprise console, command center, agent/policy and approval tools, runtime, gateway, incidents, verification and audit. Public showcase and searchable preview guide build separately. Browser token issuance and administrative flows use the documented API. A full organization administration and cost console remain open |
| Deployment and operations | PARTIAL | Local Compose, optional MCP and OTel, backup and restore exercise, standalone Helm artifacts, and enterprise CI definition. Cluster deployment, hosted infrastructure, independent qualification and promotion are external gates |
| Billing | PARTIAL | Persisted monthly action usage and race-safe enforced action limits. Plans, subscription lifecycle, trial/entitlement accounting and provider adapter remain open |

## B. End-to-end acceptance coverage

| Journey | Status | Evidence |
| --- | --- | --- |
| 01 Organization, authentication, registry and isolation | IMPLEMENTED_AND_TESTED | TCP service, two durable organizations, scoped claims, restricted PostgreSQL role and cross-tenant API checks |
| 02 Third-party SDK registration and Studio | IMPLEMENTED_AND_TESTED | Python enrollment against Compose and browser registry using the same authoritative API |
| 03 Allowed MCP invocation | IMPLEMENTED_AND_TESTED | Independent official MCP SDK endpoint and client interoperated across real TCP. The Compose route also reached a separate peer |
| 04 Denied MCP invocation has no effect | IMPLEMENTED_AND_TESTED | Explicit policy test inspected target calls; denied requests did not reach the peer |
| 05 Multi-stage approval and independently verified effect | IMPLEMENTED_AND_TESTED | Two separate human roles, exact counter approval, conditional database effect, independent observation, and receipt. MCP approval tested separately |
| 06 Reject changed approved operation | IMPLEMENTED_AND_TESTED | Changed inputs with the same key and changes after policy republication yielded conflicts |
| 07 Credential revocation | IMPLEMENTED_AND_TESTED | Existing agent token denies subsequent requests. In-flight external effects require reconciliation |
| 08 Worker crash and recovery | PARTIAL | Actual worker exit after claim, expiry and durable fence advancement passed. A marked effect remained uncertain without automatic replay. Real consequential connector recovery remains open |
| 09 Hostile-code containment | UNSUPPORTED | No qualified sandbox provider is enabled |
| 10 Distributed traces | PARTIAL | Local OTLP collector and control-plane spans. End-to-end correlation through every worker and external system remains open |
| 11 Evidence integrity and tamper detection | IMPLEMENTED_AND_TESTED | Exported real events, verified chain and rejected altered export contents |
| 12 PostgreSQL operation plus observed postcondition | IMPLEMENTED_AND_TESTED | Conditional write, separate SQL observation of revision and action marker, digest receipt |
| 13 Connected customer repair | PARTIAL | 94 existing reference integration tests passed, including real PostgreSQL and scoped verification. The enterprise repair adapter remains open |
| 14 Incident and disablement | PARTIAL | Real denied actions emitted a durable alert, which was acknowledged and linked to an incident, and credential revocation denied further actions. Live Studio created a linked case and displayed its timeline |
| 15 SCIM deprovision with IdP | PARTIAL | SCIM provisioning and deprovision over TCP invalidated an existing signed bearer from a test JWKS issuer. A supported external IdP onboarding and full SCIM interoperability test remain open |
| 16 Compliance evidence | IMPLEMENTED_AND_TESTED | Bounded event mappings, manual review and applicability states, and package integrity digest |
| 17 Restart continuity | IMPLEMENTED_AND_TESTED | Control-plane restart and real Compose API/worker restart retained receipt, audit and target records |
| 18 Separately hosted enforcement | BLOCKED_BY_EXTERNAL_DEPENDENCY | Needs an authorized deployment target and network/identity boundaries |
| 19 Installation, upgrade and compatibility | PARTIAL | Checksum-ledger migration replay and local restore, preserved native entry points, packaging checks. Full upgrade/promotion qualification remains open |
| 20 Multi-organization stress | PARTIAL | Two organizations, concurrent quota race, and burst-limiting tests. Hundreds of tenants, sustained load, and crash/load scenarios remain open |

## C. Security

See [the security review](security-review.md) for limits on browser sessions, administrator-resistant evidence, process compromise and untrusted execution. The local CI artifact definition does not replace independent security review or release approval.

## D. Performance

Retain the preliminary and hardened gateway measurements and compare HTTP outcome counts under the same local load shape. The qualification used concurrent one-request client bursts against one tenant, one connector and a disposable peer on Docker Desktop. It did not model a sustained production arrival distribution. See the [performance and test record](test-results.md).

## E. Deployment

[Local preview setup](../enterprise/README.md) covers generated local credentials, compose commands, and the versioned API. Kubernetes uses operator-provided identity, database infrastructure, images, network policy and ingress. Live production deployments require further authorization and qualification.

## F. Compatibility

The open enterprise service uses separate PostgreSQL tables, settings, browser entry, and credentials. The local daemon retains its loopback validation, SQLite storage, protocol and launch path. Packaging now recognizes the opt-in enterprise extra. Tests for any unchanged entry points are tracked in [the verification results](test-results.md).

## G. Remaining work

The main gating areas are browser SSO and enterprise provisioning, authority-scoped role/permission design, qualified isolation, native enterprise orchestration, asynchronous reconciliation and outbox operations, audit retention and external anchors, operational integrations, commercial billing, and independent security and supply-chain qualification. A2A and provider-specific production connections remain open. The exact next validation actions are in [the development checkpoint](checkpoint.md).

## H. Release decision

| Profile | Decision | Gate |
| --- | --- | --- |
| Local developer preview | Supported within the demonstrated disposable profile | Compose, restricted PostgreSQL role, controlled connectors, trusted digest workflow, audited independent observations |
| Supervised enterprise evaluation | Conditional | Owned test resources, scoped identity, connector and threat-model review, operator supervision |
| Self-hosted enterprise deployment | Withhold release qualification | Live Kubernetes/IdP qualification, environment hardening, backup and operational review |
| Managed multi-tenant production | Withhold release qualification | Infrastructure authorization, security qualification, isolation, operational evidence and promotion review |
| Untrusted hosted code execution | Disabled | Qualified per-job isolation provider and independent containment evidence |
