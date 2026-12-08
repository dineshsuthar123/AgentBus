# Syndra Enterprise developer preview

The enterprise service is a separate deployment from the loopback daemon. Guard, the preview worker, and Enterprise Studio share a tenant-scoped PostgreSQL database and a versioned HTTP API. The local Syndra CLI, SQLite state, local Studio, VS Code extension, managed tools, and offline replay keep their existing entry points.

## Run the preview

For a supervised evaluation with exact-build verification, two Studio reviewers, one governed invoice update, and a signed evidence download, use the [evaluator walkthrough](supervised-evaluation.md).

Install Docker with Compose, Python 3.11 or later, and Git. The source build downloads dependencies and container base images. Run from the enterprise worktree.

```powershell
python deploy/compose/dev.py up
```

The script generates disposable database credentials and prints short-lived owner tokens for two preview organizations. Open [Enterprise Studio](http://127.0.0.1:17880/enterprise/). Enter the token for the organization you want to inspect. Studio keeps it in memory until sign-out, reload, or revocation. Use `python deploy/compose/dev.py seed` to issue fresh preview owner tokens. Use [the local OpenAPI explorer](http://127.0.0.1:17880/docs) for the API. Compose binds Studio to numeric loopback, keeps the database off the host network, and shares no local daemon credential.

To start a disposable MCP target alongside the preview, add the MCP override when running Compose.

```powershell
python deploy/compose/dev.py configure
docker compose --env-file deploy/compose/.env -f deploy/compose/compose.yaml -f deploy/compose/mcp.override.yaml up -d --build --wait
python deploy/compose/dev.py seed
```

Source-only development and the independently runnable clients are documented in [Studio](../../studio/ENTERPRISE.md) and [the MCP gateway guide](gateway.md).

## Verify an owned state change

Register an agent with capability `postgres.counter.set` and issue a short-lived agent credential. Publish a rule for this exact operation and resource, for example `counter:trial`. Use `REQUIRE_ADDITIONAL_VERIFICATION`, and add a distinct approval rule if review is required.

The agent submits an action with `POST /v1/actions/submit`. For a new counter, set `arguments` to `{"expected_revision":0,"value":42}` and supply a stable idempotency key. A reviewer uses the action ID to inspect the exact arguments and approve an applicable stage. The agent calls `POST /v1/actions/{id}/execute` after authorization. PostgreSQL applies the conditional write and persists the dispatch in one transaction. A separate read checks both the expected revision and the action marker. Get the versioned receipt from `GET /v1/actions/{id}/receipt`.

The counter is a reference business operation. A conflicting observed revision yields `CONFLICT`. A report from an ordinary external connector can yield `UNVERIFIABLE` or `UNCERTAIN`; only a trusted observer can record a verified outcome. This distinction also applies to MCP tool results.

Two read-only reference observers support `git.ref.verify` with `{"ref":"refs/heads/main","commit":"<expected-object-id>"}` and `http.document.verify` with `{"sha256":"<canonical-json-digest>"}`. The operator sets `SYNDRA_ENTERPRISE_OBSERVERS` to a catalog JSON file containing `tenant`, `kind`, `name`, `location`, and optionally `revision` for each target. For Git, point `location` to a controlled absolute Git directory and install Git in the service environment. For HTTP, use a pinned numeric HTTPS URL. A private endpoint requires `allow_private`; plain HTTP additionally requires `development_http` and preview mode. A credential can be referenced with `credential_env`. Use a resource of `git:<name>` or `http:<name>` corresponding to the catalog. These observers verify observed state. For `repair.access.verify`, register a repair observer with `kind: "repair"` and a `repair` object matching the existing correction connection manifest. The manifest and actual application credential must have only `read` and `verify` permissions. Submit the native operation ID as `{"operation_id":"<id>"}` and use the resource `repair:<name>`. The application still owns the repair transaction. Enterprise verifies normal entitlement access through its separate credential. Pending access yields `UNCERTAIN`, and a superseding refund yields `CONFLICT`. [Customer-repair integration](../product/production-customer-repair.md)

Exercise a protected invoice through the SDK, separate Studio reviewers, worker loss, lockdown, and independently verified evidence. [Mediation qualification](mediation.md)

## Identity, jobs, and evidence

- The API validates RS256 OAuth access JWTs against the configured issuer, audience, JWKS, scope, and tenant membership. Set `SYNDRA_ENTERPRISE_OIDC_ISSUER`, `SYNDRA_ENTERPRISE_OIDC_AUDIENCE`, and `SYNDRA_ENTERPRISE_OIDC_JWKS_URL`. Outside preview, bootstrap with `--without-token` and bind an owner to an IdP subject with `python -m agentbus.enterprise bind-oidc`. A human bearer request needs the `syndra:api` scope and an organization claim or verified `X-Syndra-Organization` selection. A public MCP OAuth resource also configures `SYNDRA_ENTERPRISE_MCP_PUBLIC_BASE_URL` and requires the exact resource audience and `mcp` scope. [JWT access-token profile](https://www.rfc-editor.org/rfc/rfc9068)
- Studio supports authorization code sign-in with PKCE S256. Configure a trusted browser origin, OAuth client ID, authorization and token endpoints, and a confidential-client secret for production. The redirect URI is the configured origin followed by `/v1/browser/callback`. Deployments can federate SAML at Keycloak and optionally set the IdP alias through `SYNDRA_ENTERPRISE_BROWSER_KEYCLOAK_IDP_HINT`. The `oidc.override.yaml` Compose overlay configures a disposable local broker. The Helm values live under `oidc.browser`. [Keycloak identity brokering](https://www.keycloak.org/docs/26.0.0/server_admin/#_identity_broker)
- SCIM v2 provides tenant-scoped Users and Groups with filters, projections, version preconditions, PATCH, and deactivation. Directory credentials are restricted to provisioning operations, and deactivation revokes the member's live sessions. [SCIM protocol](https://www.rfc-editor.org/rfc/rfc7644)
- The worker handles standalone digest jobs and versioned workflow graphs with named worker pools, exact approvals, lease fencing and bounded recovery. Hosted untrusted execution is disabled. [Workflow operations](workflows.md) · [Local WebAssembly qualification](wasm-isolation.md)
- Audit export validates a bounded chain of event digests to a tenant head. Tenant administrators and auditors can download event pages, and an operator-configured consumer can receive events through a transactional outbox. Alert escalation records one canonical incident with linked action provenance. [Audit witness and legal holds](audit-retention.md) · [SIEM delivery](siem-delivery.md) · [Incident escalation](incident-escalation.md)
- A2A can expose authenticated digest task operations and authorize task reads and cancellations against reviewed peers. [A2A operations](a2a.md)
- Evaluation and business plans enforce seat and dispatch limits. The preview has a metered invoice lifecycle with a local synthetic settlement adapter. [Billing operations](commercial-billing.md)
- Enable the Compose `telemetry` profile and set `OTEL_EXPORTER_OTLP_ENDPOINT=http://telemetry:4318` to export request, policy, gateway, connector, workflow, and verification spans and HTTP duration metrics. Runtime jobs and the action recovery outbox persist the trace parent through PostgreSQL so independently running workers can continue the trace. The collector's preview exporter writes summaries to its logs.

## Deployment

The Helm chart references operator-provided images, database secrets, and network destinations. PostgreSQL, a trusted identity provider, TLS ingress, and any egress policy are supplied independently. Run `helm lint` and `helm template` with explicit values and validate the rendered output for the intended cluster. See the [release and qualification record](../enterprise-readiness/implementation-matrix.md) for tested scope.

Use the dedicated Compose profile for repeatable mixed workloads and the disposable Kubernetes fixture for backup, secret rotation, and worker recovery checks. [Local qualification commands](local-qualification.md) ? [Distributed architecture](../enterprise-readiness/distributed-architecture.md) ? [Production campaign](../enterprise-readiness/production-campaign.md) ? [Performance measurements](production-performance.md) ? [Customer integration profiles](integration-profiles.md)

Before migration, make a PostgreSQL custom-format backup and preserve the role and secret configuration. Restore into a separate database first, compare tenant audit heads, and run the authorization and receipt checks. The API and workers check every bundled migration checksum at startup, and the API returns 503 from its readiness probe while a bundled migration is missing or its checksum differs. Apply the migration Job with the database administrator identity before routing traffic to the new release. The application database role has read-only access to the checksum ledger. Binary rollback must use a schema compatible with the previous service. Recover from an incompatible migration with the verified backup in a separate restoration, followed by an operator-approved cutover.

The public showcase is a static build served separately. It has searchable guides, a local installation Launchpad, and an illustrative walkthrough. It has no API connection to a visitor's daemon or enterprise service.
