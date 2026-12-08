# Syndra Enterprise implementation verification

The enterprise source is on branch `feature/syndra-enterprise-20261120` in its own local worktree. `git worktree list` prints the absolute path. Git records the original preview at `013330143a30e049d7fa6baba7bdf3fb3a72672a`. The release-hardening comparison is pinned to `a6bf56ea14fe8343c5c9a3d0824161bfea0bb5bf`.

The [machine-generated coverage report](evidence/completion-coverage.json) records the source revision, change counts, tracked Git blob IDs, API paths, JUnit report hashes and test outcomes. Deployment fixtures record their own revisions. [Coverage generator](../../scripts/enterprise_coverage.py)

| Component | Source and executable entry point | Verified behavior |
| --- | --- | --- |
| Guard and policy | [API factory](../../agentbus/enterprise/app.py), [action service](../../agentbus/enterprise/actions.py), [policy](../../agentbus/enterprise/policy.py), [OpenAPI](../../protocol/syndra-enterprise-v1.openapi.json) | Policy simulation and version binding, staged approval, credential revocation, concurrent dispatch budgets, emergency lockdown |
| Browser identity and provisioning | [Browser session](../../agentbus/enterprise/browser_identity.py), [SCIM](../../agentbus/enterprise/scim.py), [resource scope](../../agentbus/enterprise/scopes.py), [identity acceptance](../../scripts/enterprise_identity_acceptance.py) | Chromium sign-in and logout using Keycloak, PKCE S256, SAML via an independent signing realm, live session revocation on member deprovisioning, tenant-scoped SCIM users and groups |
| MCP and A2A | [MCP router](../../agentbus/enterprise/gateway/__init__.py), [upstream HTTP](../../agentbus/enterprise/gateway/upstream.py), [stdio bridge](../../agentbus/enterprise/gateway/stdio.py), [A2A SDK](../../agentbus/enterprise/a2a.py) | Independent MCP HTTP and stdio clients, approved catalog enforcement, HTTP connection reuse without cookie forwarding, A2A v1.0 message dispatch behind approval with hash-only receipts |
| Runtime and verification | [Worker](../../agentbus/enterprise/runtime/worker.py), [transactional outbox](../../agentbus/enterprise/reconciliation.py), [typed observers](../../agentbus/enterprise/observations.py) | Lease fencing, replay safety, recovery after an interrupted committed write, trace parent across PostgreSQL into a separate OTLP worker, and verified entitlement state through the correction application's normal authorization path |
| Evidence, SIEM, and incidents | [Operations API](../../agentbus/enterprise/operations.py), [retention controls](../../agentbus/enterprise/audit_retention.py), [external witness](../../agentbus/enterprise/audit_witness.py) | Incident triage in Studio, bounded SIEM pages without raw audit details, legal holds, and independently signed audit checkpoints |
| Subscription foundations | [Billing](../../agentbus/enterprise/billing.py), [dispatch policies](../../agentbus/enterprise/enforcement.py), [Studio administration](../../studio/src/enterprise/Enforcement.tsx) | Trial expiry, entitlements, rollback-safe dispatch metering, scoped budgets and lockdown |
| Deployment | [Compose](../../deploy/compose/compose.yaml), [Helm](../../deploy/helm/syndra-enterprise), [acceptance](../../scripts/enterprise_preview_acceptance.py) | Local PostgreSQL-backed Compose journeys and backup restoration, plus a one-node Kubernetes deployment with a migration job, restricted-role worker, Studio proxy, and enforced Calico ingress policy |

## Database source

The [migration directory](../../agentbus/enterprise/migrations) contains `001` through `011`. The base migrations define the tenant control plane, durable runtime and security operations. Follow-up migrations add browser identity, directory provisioning, signed audit retention, recovery outbox, dispatch budgets, project access, plan entitlements and runtime trace context. Run them with `python -m agentbus.enterprise migrate` using an administrator DSN. The API and worker use the restricted service role.

## Executed checks

The full native Python collection completed with zero failures on both platforms. Windows recorded 2,202 passed and 13 skipped. Linux recorded 2,179 passed and 36 skipped. The Windows run used a shallow disposable test path. The Linux fixture used a standard non-root home and an init process for orphan cleanup. The Linux archive was created from the recorded source revision. Local PostgreSQL cases were enabled on both platforms.

The enterprise Python suite passed 41 cases against PostgreSQL and independent MCP, A2A and OTLP peers. Studio passed 208 tests and its typecheck and lint. VS Code passed 104 tests and its packaged VSIX contents audit. The native customer-repair PostgreSQL suite passed 39 cases with its real database option enabled. The machine report records executed native, enterprise and supporting JUnit reports separately.

The Compose browser journey completed ten checked states without the selected axe accessibility violations, browser errors or external requests. The separate Keycloak identity journeys completed OIDC and brokered SAML sign-in and logout. PostgreSQL backup and restore matched six organization audit heads. The five-minute gateway run returned the expected result on all 525 scheduled requests at 1.75 requests per second. Successful response p95 was 484.22 ms and p99 was 2,866.81 ms during concurrent local validation.

Dependency audits reported zero known vulnerabilities in the inspected Python and npm dependencies. The source, Python archive and VSIX scan reported zero findings. The two builds produced byte-identical wheels. The source archives passed the repository's normalized content comparison and had different timestamp metadata. Distribution smoke verified the package contents and entry points.

An earlier Windows run exposed a release-report failure when Git timed out enumerating ignored files. Doctor now finishes the report with a failed sensitive-filename check when Git cannot complete the inventory. The regression test forces that timeout. Earlier nested-worktree failures were resolved by shortening the disposable test root. [Doctor implementation](../../agentbus/doctor.py) ? [Regression test](../../tests/test_product_doctor.py)

## Reproduce the evidence

Run these checks from the enterprise checkout. The optional native PostgreSQL cases use `SYNDRA_TEST_POSTGRES=1` with PostgreSQL binaries on PATH. The enterprise cases use disposable databases supplied through `SYNDRA_ENTERPRISE_TEST_ADMIN_DSN` and `SYNDRA_ENTERPRISE_TEST_DSN`. On Windows, use a fresh shallow pytest temporary directory when nested Git worktree tests hit a platform path limit. The workspace's enterprise CI definition pins the independent MCP and A2A SDKs used by the tests.

```powershell
python -m pytest tests --ignore=tests/enterprise --junitxml=.tmp/native.xml
python -m pytest tests/enterprise --junitxml=.tmp/enterprise.xml
npm --prefix studio run typecheck
npm --prefix studio run lint
npm --prefix studio test
npm --prefix extensions/vscode test
python -m scripts.enterprise_preview_acceptance --browser --restore --output .tmp/compose.json
python -m scripts.enterprise_gateway_soak --seconds 300 --rate 1.75 --output .tmp/gateway-load.json
python -m scripts.enterprise_coverage --junit .tmp/native.xml --junit .tmp/enterprise.xml --fixture-report .tmp/compose.json --fixture-report .tmp/gateway-load.json --output .tmp/coverage.json
```

## Qualification boundaries

- Browser SAML and OIDC passed with disposable local Keycloak realms. Customer issuer policies, signing-key rotation, multiple business units and provisioning from a commercial directory remain to be qualified. A human resource grant currently covers one project and optionally one environment.
- MCP HTTP implements revision `2026-07-28`. The local stdio bridge also negotiates `2025-11-25`. Subscriptions, extension negotiation and multi-round-trip calls remain open. The A2A adapter covers outbound unary text messages to reviewed peers. Inbound A2A, task streaming and external agent discovery remain open.
- PostgreSQL supports leased, tenant-scoped built-in jobs. General workflow graphs, arbitrary-agent scheduling and hostile execution still require implementation and qualification. Hosted untrusted execution reports unavailable.
- Independent verification covers the configured counter, Git, HTTP and connected repair operations. The repair application owns approvals and writes under its domain contract. Generic external responses may remain unverified or uncertain. Environment-supplied signing and evidence storage require independent operational custody.
- Studio provides incident and audit views, SIEM event pages, retention, access restrictions, directory, budgets and subscription administration. The SIEM export uses a tenant-authenticated pull API. Collector acknowledgement, destination indexing and customer retention belong to the deployment.
- Subscription plans and limits work locally. Merchant billing, invoicing, payment provider events and production support operations remain open.
- Kubernetes exercised a disposable single-node cluster. Production TLS, IdP egress, multi-node availability, disaster recovery, sustained production-load capacity and an independent security assessment still need qualification. The Compose workload samples a reviewed fixture at the specified rate and duration.

Earlier checkpoint and matrix files describe the original preview. This verification record and the attached test evidence describe the subsequent implementation.

## Release decision

The verified adapters and deployment are suitable for controlled local integration. Production release still depends on the open boundaries above and qualification of the intended identity, workload isolation, and operating environment.
