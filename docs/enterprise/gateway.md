# Syndra Guard MCP gateway

The gateway serves `POST /v1/mcp/{connector}` through the enterprise service. It selects the connector using the authenticated agent's organization and the route name. Tool calls, resource reads, and prompt retrieval go through the same action creation, policy evaluation, approval chain, and one-time dispatch permit as other enterprise actions. Use `GET /v1/actions/{id}` to inspect a persisted operation.

## Wire contract

The gateway speaks MCP `2026-07-28` over Streamable HTTP. It implements `server/discover`, `ping`, reviewed catalog lists, `tools/call`, `resources/read`, and `prompts/get`. It validates the declared version, method and name against the request body and binds reviewed `Mcp-Param-*` fields to the corresponding arguments. Clients send the standard per-request metadata and both JSON and SSE in `Accept`. The gateway accepts bounded JSON or request-scoped SSE from the upstream and returns a validated JSON-RPC result. [MCP Streamable HTTP specification](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http)

The HTTP gateway advertises `2026-07-28`. The client-side stdio bridge also supports `2025-11-25` for reviewed tools, resources and prompts. Both paths enforce the gateway's configured catalog. The HTTP gateway supports opt-in resource update subscriptions. Task extensions, list-change notifications, subscriptions over stdio, and multi-round-trip interactions remain unavailable. [MCP versioning and compatibility](https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning)

To launch the bridge, configure the local MCP client to execute `python -m agentbus.enterprise.gateway.stdio`. Set `SYNDRA_GATEWAY_URL` to the reviewed HTTP connector URI and `SYNDRA_GATEWAY_TOKEN` to its scoped agent credential in the process environment. The bridge negotiates with the client over standard streams and makes bounded requests to that fixed endpoint. The MCP client sends `com.syndra/idempotencyKey` in tool-call metadata for consequential operations. Use the normal approval workflow before retrying a pending action with the same key. [MCP stdio transport](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/stdio)


### Live progress

To request live progress for a reviewed tool, resource read, or prompt, supply a string or integer at `params._meta.progressToken`. Choose a unique token for each active call. The gateway uses an independent token upstream, checks it against each progress notification, and sends strictly increasing numeric progress and an optional numeric total downstream with the original client token. Upstream messages, unrelated notifications, and invalid progress are omitted. The gateway sends at most 64 progress notifications and then one validated JSON-RPC result or error. It also accepts JSON upstreams for progress-opted calls. [MCP progress specification](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/progress)

Calls without a progress token retain the JSON response. Before any stream event, authentication, quota, policy, and approval failures retain their HTTP error status. Once SSE starts, later errors are final JSON-RPC messages on that stream. The connector's response byte and wall-clock limits continue to apply. The gateway also bounds downstream writes and holds concurrency slots until the response closes.

Closing the response stream cancels the in-flight HTTP exchange. If the gateway already dispatched the action and has no validated result, it records `UNCERTAIN` and prevents a second dispatch of the same action. Closing the connection alone provides no evidence of what changed upstream. [MCP cancellation specification](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/cancellation)

### Resource update subscriptions

Set `allow_resource_subscriptions` to `true` on a reviewed connector with at least one configured resource and a peer that supports MCP `2026-07-28` subscriptions. The gateway then advertises `resources.subscribe` in discovery. The existing action fingerprint remains stable when the option is off. Enabling it changes the reviewed connector fingerprint. [MCP subscriptions specification](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/subscriptions)

Register both `subscriptions/listen` and `resources/read` on the workload. Both operations require an explicit `ALLOW` for the same `mcp:<connector>:<uri>`, with the same project and environment restrictions. The gateway forwards only exact reviewed URIs that pass both current rules. A request can select up to 16 URIs. The acknowledgment lists the intersection of the gateway's permitted URIs and the peer's acknowledged URIs. Catalog change and extension filters are omitted from the acknowledgment. A read requiring approval or additional verification is ineligible for notifications.

An upstream subscription attempt consumes the connector's distributed request quota and the applicable dispatch and plan budgets. The durable admission audit event stores the policy version, number of allowed URIs and a digest of the allowed scope. The gateway checks the original workload credential, tenant, agent, policy and lockdown before acknowledging the permitted resources and before forwarding each update. The notification carries only the reviewed URI and the downstream subscription ID. Fetch actual resource contents with a separate governed `resources/read`.

Subscribe through the official Python SDK's `Client.listen(resource_subscriptions=[...])` on a modern Streamable HTTP connection. The server allows up to eight simultaneous streams per API process and two per connector within its configured concurrency bound. Subscriptions have a separate upstream pool, a 60-second lifetime, ten-second SSE keepalives and a two-second downstream write limit. The configured upstream response byte limit and a 256-event limit apply. The client can close the stream or re-listen after a cutoff or peer interruption. Re-fetch state on reconnect to cover updates that occurred while disconnected. [Official MCP Python SDK subscription interface](https://github.com/modelcontextprotocol/python-sdk/blob/main/src/mcp/client/subscriptions.py)

## Connector inventory

Set `SYNDRA_ENTERPRISE_MCP_CONNECTORS` to an operator-owned JSON file containing an array of reviewed connectors and restart the service to load it. Each record has a tenant slug, a route name, a pinned upstream IP URL, a revision, and explicit tools, resources, or prompts. The generated example shows the exact shape. Set `enabled` to `false` to disable a route on restart. Keep tenant-specific upstream credentials in separate environment variables referenced by `credential_env`. Changing the approved connector definition changes the action fingerprint. When rotating a credential that also changes upstream permissions, update the connector revision in the same deployment.

Use HTTPS with an IP subject alternative name on the upstream certificate. Setting `allow_private` permits explicitly reviewed private addresses. The additional `allow_development_http` flag permits HTTP on those addresses for isolated fixtures. Apply infrastructure-level egress controls in self-hosted deployments. The client uses the pinned URL, disables redirects and proxy inheritance, and sends only the connector credential upstream. Agent bearer credentials stay at the gateway.

The gateway returns an operator-reviewed catalog filtered by the current policy. The catalog omits upstream descriptions and annotations. Administrators review catalog and upstream deployment revisions together. Upstream catalog discovery and drift detection are separate qualification gaps.

### Request budgets and recovery

Each enabled connector has a `requests_per_minute` budget shared by all API replicas connected to the same PostgreSQL primary. The authenticated tenant and reviewed connector name identify the bucket. Revisions and replica restarts keep the current bucket. The database uses UTC minute boundaries and retains the strictest configured limit it observes within the window. Deploy the same connector configuration to each replica. The window can admit one full batch just before a boundary and another just after it.

The gateway admits the authenticated request to a bounded process-local concurrency slot before charging its shared budget. Every admitted connector request consumes capacity, including discovery, invalid request bodies and policy denials. Exhaustion returns HTTP `429` with `Retry-After`. A quota database failure returns HTTP `503` before action creation or dispatch. Application-level action and dispatch budgets still apply before invoking an upstream.

Each replica keeps a separate pool and recovery circuit per connector. Three consecutive upstream transport or response-validation errors open its circuit for 30 seconds. After the cooldown, one guarded call probes the peer. An approved call must supply its own valid action and idempotency key. The gateway never replays a previous dispatch to test recovery. A successful probe restores local capacity, while an interruption leaves the action eligible for normal reconciliation. API and connector concurrency remain per process, so choose replica counts and ingress limits together.

For a public OAuth resource, configure `SYNDRA_ENTERPRISE_MCP_PUBLIC_BASE_URL` to the gateway's HTTPS origin and configure the enterprise OIDC issuer and JWKS. The protected-resource metadata URI is `/.well-known/oauth-protected-resource/v1/mcp/{connector}`. The gateway passes the exact resource URI to the control-plane token verifier for authorization, evaluation, action creation, and dispatch. [MCP authorization](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization)

## Run the disposable example

Install the enterprise dependencies and the exact official MCP SDK version used for the interoperability tests.

```powershell
python -m pip install -e '.[enterprise]' 'mcp==2.3.0'
python -m uvicorn examples.enterprise_gateway.upstream:app --host 127.0.0.1 --port 8121
```

In a separate shell, generate a connector catalog for a bootstrapped development organization and set its path before starting the enterprise service.

```powershell
New-Item -ItemType Directory -Force .syndra | Out-Null
$connectorJson = python -m examples.enterprise_gateway.connector lab
$connectorJson | Set-Content -Encoding utf8 .syndra/mcp-connectors.json
$env:SYNDRA_ENTERPRISE_MCP_CONNECTORS = (Resolve-Path .syndra/mcp-connectors.json).Path
python -m uvicorn agentbus.enterprise.app:create_app --factory --host 127.0.0.1 --port 8120
```

Register a service agent with the `tools/call` capability. Publish policy rules allowing `mcp:label-fixture:read_label` and requiring approval for `mcp:label-fixture:change_label`. Assign the short-lived agent credential to `SYNDRA_GATEWAY_TOKEN` in the client process.

```powershell
python -m examples.enterprise_gateway.client catalog
python -m examples.enterprise_gateway.client read
python -m examples.enterprise_gateway.client change welcome --revision 0 --key fixture-label-0
```

A pending mutation returns the persisted action ID. Review the exact inputs and approve the action through the enterprise API or Studio. Repeat the same command with the same application-level idempotency key. The gateway rejects a changed request reusing the key, and completed or uncertain actions cannot be dispatched again. The fixture's SQL conditional write also requires the original revision.

Supply `Idempotency-Key` on consequential calls or pass `com.syndra/idempotencyKey` in MCP request metadata. The managed SDKs accept it as a tool call option. Use a new key for a genuinely new operation. Inspect the action record before deciding how to reconcile an interrupted request.

The fixture's separate read operation can observe its updated state. The generic gateway records an upstream reply as `UNVERIFIABLE` and interruption or invalid response as `UNCERTAIN`. To exercise a protected independent observer and a receipt, use the control plane's PostgreSQL counter operation.

Run the TypeScript example against the same route and credential using Node.js 22.17 or later.

```powershell
node --experimental-strip-types examples/enterprise_gateway/client.mts
```

The control-plane clients expose agent enrollment, scoped credential issuance, policy evaluation, action creation, approval, controlled execution, and receipt retrieval. The Python SDK's `receipt_integrity` verifies the server's content digest. Receipt integrity is a consistency check within the evidence system.

## Validate

```powershell
python -m pytest tests/enterprise/test_gateway.py -q
```

With disposable PostgreSQL administrator and service-role DSNs in `SYNDRA_ENTERPRISE_TEST_ADMIN_DSN` and `SYNDRA_ENTERPRISE_TEST_DSN`, run:

```powershell
python -m pytest tests/enterprise/test_gateway.py tests/enterprise/test_gateway_scaling.py tests/enterprise/test_gateway_subscriptions.py -q
```

The quota test sends concurrent tool requests across two real API replicas. It checks upstream dispatch counts, restart continuity, separate tenant and connector buckets, database role isolation, and window rollover. The transport tests cover bounded local admission, cooldown recovery and typed approval and quota errors in the Python and TypeScript SDKs.

Install `mcp==2.3.0` to run the optional independent network interoperability cases against the official client and server in both JSON and SSE modes. The subscription case runs both SDK peers over TCP through the normal control plane with PostgreSQL. It checks resource and approval filtering, live policy changes, revoked credentials, lockdown, inactive entitlements, tenant isolation, and slot availability for short reads. SEP-2663 Tasks remains unavailable in the qualified SDK and gateway. [Official MCP Python SDK v2 artifact](https://pypi.org/project/mcp/2.3.0/) · [MCP Python SDK v2 changes](https://github.com/modelcontextprotocol/python-sdk/blob/main/docs/whats-new.md) · [MCP Tasks extension](https://tasks.extensions.modelcontextprotocol.io/specification/2026-07-28/tasks)


### Measure local gateway load

With the same disposable database environment, select an output path for the optional load profile.

```powershell
$env:SYNDRA_GATEWAY_LOAD_REPORT = Join-Path (Get-Location) gateway-load.json
python -m pytest tests/enterprise/test_gateway_load.py -q
```

The November 22, 2026 run used a fresh, migrated PostgreSQL 16.16 database in Docker on a 16-logical-core Windows host. Two API replicas handled one tenant's requests through two independent HTTP peers, using JSON and request-scoped SSE. Each upstream added a 20 ms fixture delay. The process resource figures include the client, both gateways, and both peers. [Raw results](gateway-load-2026-11-22.json)

| Concurrent clients | Requests | Successful | Requests/s | p50 ms | p95 ms | p99 ms |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 10 | 30 | 30 | 14.39 | 532.953 | 952.012 | 958.743 |
| 100 | 300 | 300 | 20.00 | 4,407.453 | 5,324.208 | 5,420.882 |

A prior run on the shared acceptance database returned one HTTP `503` at 100 concurrent clients. The reproduced run completed all 330 calls. The high tail latency and intermittent shared-environment failure leave the 100-client profile unqualified for a deployment latency or availability objective. The profile covers short bursts in a single tenant. A 1,000-client profile and a sustained distributed soak require separate measurements.


## Govern messages to reviewed A2A peers

The Python SDK's `GovernedA2AClient` sends A2A 1.0 JSON-RPC `SendMessage` to a configured endpoint. Register the calling agent with `a2a.message.send` and authorize the matching `a2a:<peer>` resource. The SDK binds the action to the message and endpoint digests, then collects an authorized dispatch before sending. Use the same idempotency key and text when retrying after approval.

The peer response remains in the SDK caller's process. Syndra stores a report digest and classifies the reported result as `UNVERIFIABLE`. A failed exchange is `UNCERTAIN`, and the SDK refuses to replay an already dispatched action. The SDK also supports streamed sends and task subscriptions with a tenant-bound delegation. [Governed A2A streaming](a2a.md#stream-from-a-reviewed-remote-peer) ? [A2A JSON-RPC binding](https://a2a-protocol.org/v1.0.0/specification/#9-json-rpc-protocol-binding)
