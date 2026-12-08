# Governed Agent2Agent integration

Syndra exposes a bounded digest verification agent through the A2A 1.0 JSON-RPC binding. The same enterprise service serves its Agent Card at `/.well-known/agent-card.json` and accepts authenticated calls at `/v1/a2a`. Enable the interface with `SYNDRA_ENTERPRISE_A2A_PUBLIC_ENDPOINT`, using its complete HTTPS URL in production. Developer preview accepts a loopback HTTP address. [A2A Agent Card and JSON-RPC binding](https://a2a-protocol.org/v1.0.0/specification/#8-agent-discovery-the-agent-card)

The inbound interface accepts a scoped registered service agent credential. Register capability `a2a.runtime.digest.verify` and publish an applicable rule for resource `a2a:runtime:digest.verify.v1`. The policy and A2A ownership checks run in the same PostgreSQL transaction that admits the native job. Eligible decisions are `ALLOW` and `REQUIRE_ADDITIONAL_VERIFICATION`. A decision requiring human approval or deferral rejects admission. Agents can inspect or cancel their own A2A jobs while their A2A capability and credential remain active.

## Submit and manage a native job

Send an `A2A-Version: 1.0` header and a single JSON-RPC `SendMessage` request. The message uses `ROLE_USER`, a caller-generated `messageId`, and one structured JSON part containing `document` and `expected_sha256`. Calculate the digest using the native runtime's `digest` helper on the exact JSON the client will send. Protobuf-based clients may serialize integral numbers as floats, such as `2.0`. Use that representation when computing the expected digest. The submitted document is stored in the tenant's native job payload because the worker requires it for calculation. The A2A audit record contains policy metadata and the task ID. The returned artifact contains the expected and observed digests and match result.

This sample uses a disposable development organization with an installed enterprise runtime and an active tenant worker.

```powershell
$env:SYNDRA_ENTERPRISE_A2A_PUBLIC_ENDPOINT = 'http://127.0.0.1:8120/v1/a2a'
$headers = @{ Authorization = "Bearer $env:SYNDRA_AGENT_TOKEN"; 'A2A-Version' = '1.0' }
$document = @{ status = 'ready' }
$expected = python -c "from agentbus.enterprise.runtime.models import digest; print(digest({'status':'ready'}))"
$payload = @{
    jsonrpc = '2.0'
    id = 1
    method = 'SendMessage'
    params = @{
        configuration = @{ returnImmediately = $true }
        message = @{
            messageId = [guid]::NewGuid().ToString()
            role = 'ROLE_USER'
            parts = @(@{ data = @{ document = $document; expected_sha256 = $expected } })
        }
    }
}
$sent = Invoke-RestMethod -Uri $env:SYNDRA_ENTERPRISE_A2A_PUBLIC_ENDPOINT -Method Post -ContentType 'application/json' -Headers $headers -Body ($payload | ConvertTo-Json -Depth 15)
$taskId = $sent.result.task.id
$check = @{ jsonrpc = '2.0'; id = 2; method = 'GetTask'; params = @{ id = $taskId } }
Invoke-RestMethod -Uri $env:SYNDRA_ENTERPRISE_A2A_PUBLIC_ENDPOINT -Method Post -ContentType 'application/json' -Headers $headers -Body ($check | ConvertTo-Json -Depth 5)
```

Configure the endpoint before starting the enterprise service. For `returnImmediately: true`, use `GetTask` to poll or `ListTasks` to paginate owned tasks. The server offers a bounded wait for requests using blocking mode. A wait deadline preserves the task and returns its ID in the error details. Use that ID to inspect the task or resubmit the same message ID and payload. A changed payload with the same message ID is rejected. Direct Runtime API jobs cannot claim the reserved `a2a:` idempotency namespace.

`CancelTask` immediately cancels an owned queued job. A running job records a cancellation request and settles through the same durable worker lifecycle. Repeated cancellations preserve the original effect. The interface supports single-turn structured digest work, bounded pagination, polling and SSE. Push notifications, file or URL parts, and hosted user code are outside this interface. [A2A task operations](https://a2a-protocol.org/v1.0.0/specification/#3-a2a-protocol-operations)


## Observe native tasks over SSE

Use `SendStreamingMessage` with the same message shape as `SendMessage`, or call `SubscribeToTask` with the ID of an existing active task. The JSON-RPC response is a request-scoped SSE stream. It starts with the authorized task snapshot, then sends status updates and the digest artifact in durable runtime event order. Replaying a completed send returns its terminal snapshot and closes. Subscribing directly to a terminal task returns an error; use `GetTask` to retrieve it. [A2A streaming and task subscription specification](https://a2a-protocol.org/v1.0.0/specification/#35-task-update-delivery-mechanisms)

Each stream has a 15-second observation window, a two-second downstream write limit, and an active credential, tenant and exact task ownership check on every polling read. The server bounds the number of streams and blocking sends per API process to preserve capacity for short operations such as `GetTask` and `CancelTask`. A stream cutoff returns a JSON-RPC error with the task ID. Reconnect for a fresh snapshot of an active task, or use `GetTask` after completion. A disconnected client can still inspect its durable task later. Use `CancelTask` to change the task lifecycle.

## Use an approved remote peer

The Python `GovernedA2AClient` accepts an operator-reviewed endpoint and a separate upstream credential. `send_message` holds outbound text in the caller process and sends it after the control plane grants its exact one-time permit. `get_task` and `cancel_task` use separate policy capabilities, `a2a.task.get` and `a2a.task.cancel`, on `a2a:<peer>:task:<task-id>`. The actual dispatch uses the same configured endpoint. The SDK uses a new application idempotency key for each deliberate remote read and the original key when retrying an approval workflow.

An upstream response is recorded as peer-reported evidence, with an `UNVERIFIABLE` outcome for external operations. After an interrupted peer exchange the result is `UNCERTAIN` and the same action cannot dispatch again. A supervisor can inspect the action and request a separately authorized remote status read. [A2A operation semantics](https://a2a-protocol.org/v1.0.0/specification/#33-operation-semantics)

## Stream from a reviewed remote peer

The Python SDK supports A2A 1.0 JSON-RPC `SendStreamingMessage` and `SubscribeToTask`. Authorize `a2a.message.stream` on `a2a:<peer>` and `a2a.task.subscribe` on `a2a:<peer>:task:<task-id>`. The stream and subscription each use an exact, single-use dispatch permit. The existing synchronous send, get and cancel methods keep their separate policy operations. [A2A JSON-RPC streaming binding](https://a2a-protocol.org/v1.0.0/specification/#942-sendstreamingmessage)

Streaming requires an operator-provisioned `A2ADelegation` with the precise local tenant and workload agent, reviewed peer endpoint, scope revision, allowed operations, a dedicated peer bearer, and an optional upstream tenant. Use a separately issued bearer with the narrowest available peer audience and permissions. Syndra checks the live authenticated workload against the binding before submitting and checks live authority again at dispatch. Approvals bind the endpoint, request digest, and the revision and contents of the delegated scope. Change the revision when reviewing a change to the credential's permissions or audience. The peer applies its own bearer and tenant checks. This profile uses a provisioned credential, with no OAuth token exchange or automatic credential forwarding. [A2A authentication and authorization](https://a2a-protocol.org/v1.0.0/specification/#7-security)

```python
from agentbus.enterprise.a2a import A2ADelegation, GovernedA2AClient, STREAM_OPERATION
from agentbus.enterprise.sdk import ControlPlaneClient

control = ControlPlaneClient(control_url, workload_bearer)
scope = A2ADelegation(
    tenant_id=tenant_id, agent_id=agent_id, peer="reviewed-peer",
    endpoint=reviewed_url, revision="reviewed-scope-1",
    operations=frozenset({STREAM_OPERATION}), bearer=peer_bearer,
    remote_tenant="upstream-project",
)
a2a = GovernedA2AClient(control, agent_id, scope.peer, scope.endpoint, delegation=scope)
async with a2a.stream_message("Send the reviewed request", idempotency_key=operation_key) as stream:
    async for event in stream.events:
        process_peer_event(event)
```

Consume the iterator to exhaustion inside its context. One standalone message or one task followed by its status and artifact events is accepted. The SDK checks every JSON-RPC response ID and ties task updates to the original task and context. The peer exchange allows up to 256 SSE events, 512 KiB of uncompressed response, and 15 seconds after confirmed dispatch. Artifact URLs remain values supplied by the peer. They are never fetched automatically.

The caller receives the live events. The control plane retains a digest of the ordered canonical events and their count, through its existing result-evidence digest. A valid closing event and EOF record `UNVERIFIABLE`. Early exit, timeout, malformed events and premature EOF record `UNCERTAIN`. If a report cannot be stored, the existing reconciliation outbox retains the pending effect. The SDK does not retry the remote call or send cancellation on stream exit. To inspect a task again, make a separately authorized `subscribe_task` or `get_task` call with a new idempotency key. [A2A task lifecycle and streaming](https://a2a-protocol.org/v1.0.0/specification/#35-task-update-delivery-mechanisms)

## Test interoperability

```powershell
python -m pip install -e '.[enterprise,dev]' 'a2a-sdk[http-server]==1.3.1'
python -m pytest tests/enterprise/test_a2a_inbound.py tests/enterprise/test_a2a.py tests/enterprise/test_a2a_outbound_stream.py -q
```

Set the disposable PostgreSQL admin and service-role DSNs through `SYNDRA_ENTERPRISE_TEST_ADMIN_DSN` and `SYNDRA_ENTERPRISE_TEST_DSN`. The tests exercise the official independent client over TCP, the native worker, tenant and workload isolation, credential revocation, bounded waits, idempotency, cancellation, restart continuity, durable trace propagation, and ordered live SSE across simultaneous streams. The outbound profile uses the independently packaged SDK peer to verify streamed send, task subscription, separate upstream scope, and ordered artifact updates. [A2A Python SDK release](https://pypi.org/project/a2a-sdk/1.3.1/)
