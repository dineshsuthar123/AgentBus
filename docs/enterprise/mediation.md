# Complete mediation for a protected invoice

## Deployment profiles

In the routed profile, an agent voluntarily calls Syndra. Syndra governs the operations it receives. A credential or endpoint the agent can use independently remains outside that authority.

In the enforced invoice profile, the agent has a scoped Syndra credential and no writer credential, observer credential, catalog mount, or container-engine socket. The target listens on a control-plane loopback interface in a different network namespace. The restricted agent shares the Studio network namespace for the preview SDK's loopback connection. The actual API listeners visible through that namespace retain all normal authority checks. The target checks its credential even inside the control-plane namespace. Only the target and its original writer receive the write credential. The API and replacement worker receive the observer credential. The target's handlers independently enforce the write and read roles.

The trusted components are the local Docker host and daemon, the network configuration, the Studio proxy, Syndra API and workers, restricted PostgreSQL role and tenant guards, and the target service and its separate history. Docker, database, target and secret-store administrators remain privileged. The fixture does not exercise hostile-code isolation or a physically separate failure domain. A production enforced profile needs an independently controlled target ingress and deny-by-default agent egress with no alternate write credential or route.

## Run the owned Studio journey

Use locally present API and Studio images tagged with the same full source revision in their OCI labels. Install the Studio Playwright dependencies and a supported browser. From the worktree, with the enterprise Python extra installed, run the fixture in an empty output directory.

```powershell
$env:SYNDRA_BROWSER_CHANNEL = 'msedge'
python -m scripts.enterprise_mediation_acceptance --service-image syndra-enterprise-service:qual-3ce868e8 --studio-image syndra-enterprise-studio:qual-3ce868e8 --output .tmp/mediation-invoice
python -m scripts.enterprise_mediation_evidence .tmp/mediation-invoice
```

The command generates a unique Compose project, PostgreSQL volume, short-lived principals, and credential pairs. It uses a numeric loopback browser port. If another local fixture holds the default port, supply a different unprivileged port with `--port`. The command starts the explicit fixture services and removes its project, network and database on exit. The agent receives its workload token on stdin. Browser identities are available only to the fixture subprocess. Output files contain the synthetic reviewer identities, approved arguments, audit sequence, target history, and checksums.

The SDK agent requests invoice revision 0 to move from draft to approved. Two distinct human-role browser sessions inspect the exact resource, arguments, and operation fingerprint. The fixture tests changed arguments, alternate dispatch/completion, and direct execution of a workflow-reserved action. It queues the reviewed action in the verified-effects pool. The peer commits the revision, closes the connection without a response, and leaves proof in SQLite. The harness sends SIGKILL to the dispatch worker after the observer read reaches the act of waiting for evidence. A replacement worker with only the observer identity records the exact receipt and advances the original workflow. The original operation key remains linked throughout. The security reviewer applies lockdown from Studio, which blocks another approved action, and the owner revokes the original workload credential. The browser exports the audit page.

An independent standard-library process checks the fixture's full genesis-to-head export without trusting the server's integrity flag. It verifies the declared tenant and action inventory, contiguous event hashes, approval role order and fingerprint, lockdown and revocation order, receipt content digest, and independently copied operation and revision records. The checked export is unsigned. Signer rotation, witnessed checkpoint consistency and immutable retention are separate profiles. [Recorded fixture and raw exports](../enterprise-readiness/evidence/mediation-journey/) [Witness and archive profile](audit-checkpoints.md)

## Write capability boundaries

All four reviewed adapters consume a one-use local permit before a send. Cancellation can prevent an unused permit from being consumed. After a marker, a delayed or accepted request can still produce an effect, and the same identity remains assigned to reconciliation. Deliberate operator modification at the target can invalidate available evidence.

| Adapter | External state precondition | Identity, retention and observation |
| --- | --- | --- |
| HTTP invoice | The target conditionally changes the exact invoice revision and atomically records the operation key and revision. | Each key has one retained result. The configured observer independently matches operation and historical revision. Preserve both across target restarts and the verification window. Missing evidence stays uncertain. [Contract](verified-connectors.md) |
| Git ref | A local reftable transaction checks the exact old object and fast-forward ancestry. | Create-only operation and retained-commit refs bind the write and exact repository. Preserve `refs/syndra/effects`. A changed live branch alone supplies no operation proof. [Contract](git-connector.md) |
| GitHub text commit | The remote commit call binds the exact branch node and `expectedHeadOid`. | The observer checks the exact operation marker, parent, reviewed blob and complete tree within an eight-commit window. Hosted branch rules remain deployment-specific. Missing or rewritten history can leave an uncertain result. [Contract](github-connector.md) |
| Kubernetes scale | A JSON Patch tests UID, resource version, generation and replica count on a named object. | The same patch binds the operation annotation. The observer checks the exact annotation and controller rollout. Missing object or marker can leave uncertainty. Retain markers through investigation. [Contract](kubernetes-connector.md) |

## MCP authorization boundary

Syndra's reviewed HTTP MCP resource-server profile uses version `2026-07-28`. Its stdio compatibility bridge supports `2025-11-25` and keeps its separately configured bearer on the bridge process. Public MCP uses protected-resource metadata with each configured route as the expected access-token audience. A valid signed token for a different resource, issuer, tenant identity, or API scope cannot act as the reviewed capability. An independent positive test complements the refusal cases. [Current authorization](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization) [Stdio-era authorization](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization) [OAuth resource indicators](https://www.rfc-editor.org/rfc/rfc8707)

The bridge uses reviewed operator credentials upstream and does not offer the downstream OAuth proxy registration and consent flows described in MCP security guidance. The gateway constructs each upstream authorization header from the connector's separate credential, and it keeps the inbound caller bearer within the authority layer. Production OAuth registration, consent, authorization-server metadata policy and TLS need qualification with the chosen clients and issuer. With token exchange, a separate token audience alone does not establish a continuing link to revocation. [MCP security guidance](https://modelcontextprotocol.io/docs/2026-07-28/tutorials/security/security_best_practices) [OAuth token exchange](https://www.rfc-editor.org/rfc/rfc8693)

Connector targets are operator configured with numeric addresses. Reviewed routes reject disallowed address categories and redirects. Trusted OAuth issuer and JWKS configuration is independent of the connector address policy. The current route catalog is loaded by each process and a deployment must replace or drain old processes to withdraw a connector catalog revision. The stateless route authenticates every request. The subscription profile rechecks current authority during the stream and on reconnect. Legacy session reuse and Tasks remain outside the supported gateway profile. [Gateway destinations and transport](gateway.md) [Resource authorization acceptance](../../tests/enterprise/test_control_plane.py) [Live subscription and reconnect acceptance](../../tests/enterprise/test_gateway_subscriptions.py)