# Enterprise model governance

The broker exposes bounded, plain-text, nonstreaming generation for a registered workload with the `model.generate` capability. A current enterprise policy must explicitly allow the resource `model:<model_id>`. Workload identity, capability, organization lockdown, dispatch entitlements and budgets are checked again at dispatch. Tenant membership and permission checks also govern the Studio Model governance view.

## Bind a provider

Set `SYNDRA_ENTERPRISE_MODEL_PROVIDERS` to the path of an operator-controlled JSON array. Each entry names exactly one tenant and model alias. The tenant can publish prices and token ceilings for that alias. Endpoint URLs, remote model names and credentials belong to the deployment operator.

```json
[
  {
    "tenant_id": "example",
    "model_id": "reviewer",
    "provider": "azure_openai",
    "endpoint": "https://deployment.example.invalid/openai/v1/chat/completions",
    "provider_model": "review-deployment",
    "response_model": "review-model-2026-01",
    "credential_env": "EXAMPLE_REVIEW_API_KEY"
  }
]
```

| Profile | Fixed endpoint path | Authentication | Accounting fields |
| --- | --- | --- | --- |
| `openai_compatible` | `/v1/chat/completions` | Optional bearer key | `usage.prompt_tokens` and `usage.completion_tokens` |
| `azure_openai` | `/openai/v1/chat/completions` | Required `api-key` header | `usage.prompt_tokens` and `usage.completion_tokens` |
| `ollama` | `/api/generate` | Optional bearer key for a trusted proxy | `prompt_eval_count` and `eval_count` |

`response_model` defaults to `provider_model`. Configure it explicitly when the provider returns a different, stable model identity. Configure the same binding file and secret across API replicas. Credential variable names are bound to one tenant. A change to the configured endpoint, model identity or credential reference requires a new model-policy revision. TLS is required outside preview. Preview also supports numeric loopback HTTP for owned fixtures. Provider calls use bounded pooled connections, a finite request deadline, no redirect following and no ambient HTTP proxy settings. [OpenAI API reference](https://developers.openai.com/api/reference/resources/chat) · [Azure v1 chat reference](https://learn.microsoft.com/en-us/azure/foundry/openai/latest) · [Ollama generate reference](https://docs.ollama.com/api/generate) · [Ollama generation options](https://docs.ollama.com/modelfile)

## Configure admission and generate

1. An organization owner, admin, security admin or policy admin sets `PUT /v1/models/budget` with an expected revision, a monthly token ceiling and a monthly `monthly_nano_usd` ceiling. Revision zero creates the budget. The meter associates each request with its UTC dispatch month. One dollar equals one billion nano USD.
2. An authorized administrator publishes `PUT /v1/models/policies/{model_id}` with an expected revision, `enabled`, input and output token ceilings and integer nano USD prices per input and output token. The catalog shows binding availability, policy revision and the last recorded provider outcome.
3. The workload posts `model_id`, `idempotency_key`, `prompt` and `max_output_tokens` to `POST /v1/models/requests`. Admission reserves the full configured input ceiling and requested output ceiling at the stored price revision. UTF-8 bytes plus 64 provide a conservative input preflight for the supported text contract. The provider contract governs actual tokenizer overhead. The broker sends the output ceiling upstream and checks provider-reported limits on return.
4. The workload supplies the same `prompt` to `POST /v1/models/requests/{request_id}/dispatch`. The broker atomically consumes the dispatch permit before opening the provider connection. Two API replicas cannot dispatch the same reservation. A repeated key with different input receives a conflict. A repeated dispatch for the same request returns its recorded state. Successful initial dispatch can return plaintext to the active caller. PostgreSQL and audit retain digests and accounting metadata.

`GET /v1/models/requests` and `GET /v1/models/requests/{request_id}` show the request lifecycle and price revision. A workload sees its own records. Organization-wide administrators and auditors can inspect tenant requests. Rows retain project, environment and agent attribution. Studio supports provider and pricing inspection, budget changes, request cancellation and evidence reconciliation according to role.

## Recovery and accounting

| Outcome | Budget behavior |
| --- | --- |
| The reservation expires or is cancelled before dispatch | Release the whole hold. An expired or cancelled idempotency key retains its terminal record. |
| A matching provider response reports valid counts | Post actual input and output usage against the pinned price and release the original hold. A response that exceeds the configured limits still posts the reported usage and blocks that model-policy revision for further dispatch. |
| The broker loses the response, the process exits, the provider returns an HTTP error, or usage or identity fails validation | Keep the full reservation as uncertain. Rate-limit and authentication failures are distinguished in the request record. An expired dispatch lease becomes visible in the uncertain queue. |
| Cancellation is requested after the provider call is authorized | Close the local transport when possible. The provider may continue working after disconnect. Keep the hold while usage remains unknown. |
| An owner or security admin reconciles confirmed independent provider evidence | Record `POST /v1/models/requests/{request_id}/reconcile` using the provider evidence reference and actual counts, or attest confirmed non-acceptance with zero counts. The audit record stores the reference digest and distinguishes operator-attested from provider-reported usage. |

The provider contracts use one pinned destination, one dispatch per reservation and explicit client retry decisions. A new attempt requires a new reservation. Reconciliation never calls the provider. Review provider records before attesting an unknown outcome. The current ledger models local budget attribution at published prices. Billing contracts, reasoning or caching discounts, live vendor environments, automatic provider-usage ingestion, provider-side cancellation guarantees and streaming require separate qualification.

## Run a reserved model request in a workflow

A `model.reservation.execute.v1` workflow step runs one previously reserved model request. Its payload contains a model alias and a reference to a private prompt available to the worker.

```json
{
  "id": "generate-review",
  "kind": "model.reservation.execute.v1",
  "payload": {"model_id": "reviewer", "prompt_ref": "review-summary"}
}
```

The workload first reserves a model request through the normal model API. Launch the workflow with `model_request_bindings`, an object mapping each model step ID to its reservation ID. The reservation belongs to the same tenant and workload. A bound reservation can be used once by its designated step. Complete any workflow approval and prerequisites before the model reservation expires after five minutes.

Apply migration 035 and upgrade the API replicas and runtime workers before setting `SYNDRA_ENTERPRISE_MODEL_WORKFLOWS=1` on the API and dedicated worker. Set `SYNDRA_ENTERPRISE_WORKER_POOL=model-reservations` on that worker and give it the same reviewed model provider catalog as the API. Set `SYNDRA_ENTERPRISE_WORKER_MODEL_PROMPTS_FILE` to a worker-only mounted JSON file. Its outer keys are tenant IDs, and each tenant maps prompt references to exact prompt text.

```json
{
  "example": {
    "review-summary": "Summarize the reviewed example in three sentences."
  }
}
```

The worker checks that the catalog prompt matches the reservation's request digest. It commits the workflow lease marker and consumes the reservation in one transaction before contacting the provider. The step result contains provider-reported usage and an output digest. Workflow state and audit contain only the references, digests and accounting metadata. Dependent steps can use the metadata and digest.

The permit authorizes one dispatch. Process loss or an unobserved provider outcome leaves accounting uncertain and preserves the held budget for broker reconciliation. A late response from the original worker can settle the model ledger without changing a workflow that has already reached a terminal state. A reservation whose permit was never consumed can still be cancelled or expire through the model broker. [Durable workflow execution](workflows.md) · [Workflow model integration tests](../../tests/enterprise/test_workflow_models.py)

## Verification

The TCP fixtures exchange the three documented wire profiles with the normal enterprise identity, policy and database layers. The PostgreSQL tests exercise competing reservations and dispatch across two API replicas, live lockdown and revocation, response limits, cancellation, process loss after provider completion and independent reconciliation with immutable pricing. They use synthetic provider credentials and loopback test servers. [PostgreSQL integration tests](../../tests/enterprise/test_model_broker.py) · [Studio interaction tests](../../studio/src/enterprise/ModelGovernance.test.tsx)
