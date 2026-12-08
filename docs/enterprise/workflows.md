# Durable enterprise workflows

A workflow definition is a tenant-owned directed acyclic graph. Publish a revision with `PUT /v1/runtime/workflow-definitions/{definition_id}` and the current `expected_revision`. Use `0` for a new definition. Owners, administrators and operators publish definitions. Publishing a new revision leaves the previous definition and its executions available.

A definition supports up to 32 steps within a 240 KiB JSON limit. Each step has a unique ID, a worker pool, priority, attempt limit and a list of prerequisite IDs. The built-in `digest.verify.v1` handler verifies an exact JSON document against its expected SHA-256. The `digest.verify_dependencies.v1` handler verifies a canonical map of successful prerequisite step IDs to results. These handlers perform deterministic computation inside the trusted worker.

Use `POST /v1/runtime/workflow-runs` with the definition ID, revision, idempotency key and total attempt budget. Set an optional `deadline_seconds` between 1 and 86,400. The default is 3,600 seconds. Run admission reserves queue capacity for all the steps in one transaction. A retry with the same key returns the existing run if its revision and budgets match.

Workers lease eligible steps from PostgreSQL. A worker visits its configured tenants in rounds and uses priority within its pool. Service owners can add worker processes that share the same pool and tenant list, or route steps to a different named pool. Studio displays workers whose registration was refreshed within 40 seconds. Configure `SYNDRA_ENTERPRISE_WORKER_TENANTS` and `SYNDRA_ENTERPRISE_WORKER_POOL` on each worker. The Helm chart supports the primary worker and additional named pools with independent replicas.

## Review and execution

`GET /v1/runtime/workflow-runs/{run_id}` includes the step states and their durable result records. Set a step's `approval_role` to require a decision from a different enabled organization member with that role. The fingerprint binds the tenant, run, pinned definition, step inputs and the successful prerequisite results. A reviewer submits it with `POST /v1/runtime/workflow-runs/{run_id}/steps/{step_id}/approval`. Identical votes can be retried. A reviewer cannot change a recorded vote or use it for another run, and an effective approval requires the reviewer's current role and organization-wide access.

The runtime scope stops admitting steps after the deadline or when the requester loses its organization-wide launch authority. A disabled workload also stops. Active leases drain through the existing runtime cancellation and reconciliation rules. A worker crash before an effect can requeue a step within its attempt budget and advances the fence on the next claim. An unknown outcome after an effect boundary stays uncertain. Failed prerequisites cancel pending work in the run.

Owners, administrators and operators can pause or resume a run with `POST /v1/runtime/workflow-runs/{run_id}/control/{command}`. Use `cancel` for a run cancellation. Developers and workload identities can cancel their own runs. Pausing prevents new claims while active steps can settle. Tenant-wide queue state remains available at `/v1/runtime/settings`.

Workflow records, approval decisions and state transitions are persisted in PostgreSQL and covered by the tenant audit chain. If SIEM push is configured, the same transaction queues the associated event. Worker execution restores the request trace context and adds the workflow and step IDs to the execution span. Studio shows the published version, pinned step input, prerequisite results, approval fingerprint, lease fence and result.

## Governed counter actions

Use the `action.counter.execute.v1` step to run a conditional PostgreSQL counter update. Its definition needs a step ID and kind. A workload launches the run with an `action_bindings` object containing an `action_id` and `fingerprint` for each counter step, keyed by step ID. The action must already belong to that workload and be ready under its action policy. A workflow can add an independent step approval.

An active binding reserves the action for its workflow step. The worker checks the original credential, action policy, current approvals, dispatch quotas, lockdown and lease together under the organization lock. The transaction writes the conditional update, recovery outbox and workflow effect marker together. A separate read verifies the result. After a worker crash, recovery reads the action marker and history before unblocking dependent steps. References to a completed action remain available in workflow evidence. A cancellation before dispatch releases the ordinary action permit and preserves the workflow binding record.

[Workflow API and authorization](../../agentbus/enterprise/runtime/workflows.py) · [Worker tests](../../tests/enterprise/test_workflows.py) · [SIEM delivery](siem-delivery.md)
## Connector-backed workflow steps

Use `action.connector.execute.v1` to run a previously submitted and approved verified action. Bind its action ID and fingerprint in the SDK or the workflow launch form. The action's approval chain and any workflow step approval are checked at intent creation and again before the single-use dispatch marker is consumed.

Run a worker in the `verified-effects` pool with the same `SYNDRA_ENTERPRISE_EFFECT_CONNECTORS` catalog as the API and the reconciliation workers. Enable connector workflow launches after upgrading all workers that share the tenant queue. Workers from earlier revisions do not understand this handler's recovery contract.

The worker commits the workflow boundary and connector intent together. After a worker exit, the outbox checks the independent target history. Confirmed success advances the graph. An unused permit can be cancelled, and ambiguous or partial outcomes require observation and remain explicitly unresolved. [Verified connector contract](verified-connectors.md)

## Model-backed workflow steps

Use `model.reservation.execute.v1` with a model alias and reviewed prompt reference. Launch with the workload's already reserved model request ID in `model_request_bindings`, keyed by step ID. The dedicated worker checks the original identity, policy, approval and lease before consuming the broker's single-use permit. The step records provider-reported usage and the output digest. [Model workflow configuration and recovery](model-governance.md#run-a-reserved-model-request-in-a-workflow)

## Worker notifications

Set `SYNDRA_ENTERPRISE_WORKER_WAKE=1` to use a dedicated PostgreSQL listener alongside periodic claim scans. The shared notification carries no tenant or job data, and only commits can signal it. PostgreSQL job rows remain the authority after reconnects and worker exits. Direct PostgreSQL connections or session pooling support the listener. [PostgreSQL notification delivery](https://www.postgresql.org/docs/17/sql-notify.html)
