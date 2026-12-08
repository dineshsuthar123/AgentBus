# Enterprise architecture decisions

## Baseline and integration

The enterprise branch starts from `d80bf65`, the local onboarding successor to the pinned release-hardening baseline `a6bf56e`. The repository inventory and key boundary contracts show that the local SQLite state, tool runtime, MCP transports, connected repair integration, trace archive, and generated Studio and VS Code types serve local use cases. Enterprise code lives in `agentbus/enterprise`; the enterprise web entry has its own bundle, API client, and token.

FastAPI and the existing Python package keep the HTTP and deployment stack familiar. PostgreSQL provides the tenancy barrier, unique idempotency keys, leases, and audit transaction boundaries. The per-tenant organization lock serializes permission-changing writes and dispatch decisions. It also serializes the audit chain and exact quota accounting. No network connection to a connector is opened while that lock is held. Measure contention before deciding whether to partition the append stream or split the gateway out of the process. [PostgreSQL row security](https://www.postgresql.org/docs/17/ddl-rowsecurity.html)

## Preview policy provider

The preview uses the deterministic `PolicyProvider` interface backed by immutable JSON rule versions and scoped inputs. It binds decisions to agent revisions, policy versions, principal and canonical request inputs. Deny wins. Unresolved approval-chain conflicts defer. Rules can match an exact resource or an explicitly requested prefix.

OPA provides general structured-data policies, evaluation APIs, and policy distribution support. Cedar provides an authorization model with explicit principal, action, resource, context and schema validation. The local benchmark checked equivalent allow and deny cases and measured a hot allow decision. The native evaluator took 1.30 microseconds per operation, OPA 1.22.4 took 19.26 microseconds including its evaluator harness, and Cedar 4.15.0 took 29.25 microseconds through its preparsed WASM binding. The preview keeps the native provider for this bounded rule format and the database consistency boundary. The benchmark excludes distributed calls, rich schemas and approval obligations. A broader language decision needs those workloads. [OPA documentation](https://www.openpolicyagent.org/docs) · [Cedar authorization](https://docs.cedarpolicy.com/auth/authorization.html)

## Isolation profile

A trusted worker with constrained containers runs a built-in digest workflow. Candidate hostile-code boundaries include a gVisor workload sandbox or a Firecracker microVM on a suitable Linux host. Each would require separately qualified workspace transfer, egress, metadata blocking, credentials, quotas, teardown, and independent containment evidence. The preview capability endpoint disables untrusted hosted execution. [gVisor security model](https://gvisor.dev/docs/architecture_guide/security/) · [Firecracker](https://firecracker-microvm.github.io/)

## Public capability comparison

These entries describe published product surfaces. Throughput, operational effort, and compatibility beyond the cited documentation were not independently measured.

| Product | Governance and integration | Runtime and evidence |
| --- | --- | --- |
| IBM ContextForge | Open-source MCP, A2A and HTTP gateway with provider discovery, management and a plugin system | Deployment and telemetry integrations documented in the public implementation. [Project](https://github.com/IBM/mcp-context-forge) |
| Microsoft Agent Governance Toolkit | Policy enforcement, identity, and framework integrations | Sandbox and reliability components. See its public implementation and deployment documentation. [Project](https://github.com/microsoft/agent-governance-toolkit) |
| Amazon Bedrock AgentCore | Managed Identity, Gateway and Policy services, with AWS integration | Managed Runtime, Observability and Evaluations. [Documentation](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/what-is-bedrock-agentcore.html) |
| Google Gemini Enterprise Agent Platform | Managed platform for creating and deploying agents, with Google Cloud identity and operations | Managed scaling, deployment and operations for agent workloads. [Documentation](https://docs.cloud.google.com/gemini-enterprise-agent-platform/scale) |
| Runlayer | Enterprise MCP connectors, agent connections and governance controls | Managed gateway with documented client and operational integrations. [Documentation](https://docs.runlayer.com/) |
| Langfuse | Open-source AI engineering platform with SDK, API, and AI Gateway surfaces | LLM tracing, evaluations, metrics, and prompt management. [Documentation](https://langfuse.com/docs) |
| OpenTelemetry | Common instrumentation and propagation framework | Operational traces and metrics including GenAI conventions. Dispatch authorization and external state verification require application logic. [GenAI semantic conventions](https://github.com/open-telemetry/semantic-conventions-genai) |
| Syndra preview | Scoped agent credentials, deterministic policy, multi-stage approvals, MCP 2026-07-28, Python and TypeScript SDKs | PostgreSQL-fenced jobs, separate read observations, outcome receipts, and tenant audit references. See the tested scope in the implementation matrix. |

Production supply-chain qualification still requires image pinning and review of dependency audits, SBOMs, and signed provenance for the exact artifacts promoted. [SLSA](https://slsa.dev/) · [GitHub artifact attestations](https://docs.github.com/en/actions/concepts/security/artifact-attestations)
