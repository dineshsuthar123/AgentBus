/* Generated from protocol/agentbus-v1.schema.json. Do not edit. */

export const CONTROL_PROTOCOL_VERSION = "1.0" as const;
export const STATE_SCHEMA_VERSION = 8 as const;

export interface AccessVerification {
  "operation_id": string;
  "status": "pending" | "passed" | "failed" | "superseded";
  "method"?: "normal_authorization_path";
  "observed_at": string;
  "revision": number;
  "allowed": boolean;
  "reason": string;
}

export interface ApprovalDecisionRequest {
  "revision": number;
  "reason"?: string | null;
}

export interface ApprovalDecisionResponse {
  "approval": ApprovalSummary;
  "idempotent"?: boolean;
}

export interface ApprovalListResponse {
  "run_id": string;
  "approvals": Array<ApprovalSummary>;
}

export interface ApprovalSummary {
  "approval_id": string;
  "run_id": string;
  "task_id": string;
  "risk_category": string;
  "reason"?: string | null;
  "requested_action": string;
  "affected_paths"?: Array<string>;
  "command"?: Array<string> | null;
  "created_at": string;
  "state": string;
  "revision"?: number;
  "approval_kind"?: "task" | "tool";
  "tool_name"?: string | null;
  "tool_version"?: ToolVersion | null;
  "capabilities"?: Array<ToolCapability>;
  "arguments_summary"?: Array<string>;
  "executable"?: string | null;
  "working_directory"?: string | null;
  "network_destination"?: string | null;
  "policy_rule"?: string | null;
  "proposed_constraints"?: Array<ToolCapability>;
  "resource_budget"?: ToolResourceBudget | null;
  "expires_at"?: string | null;
}

export interface ArchitectureBoundarySummary {
  "boundary_id": string;
  "name": string;
  "boundary_type": "layer" | "component" | "service" | "shared_library" | "generated" | "security_sensitive" | "forbidden_dependency";
  "scope": Array<string>;
  "confidence": number;
  "explanation": string;
  "forbidden_targets"?: Array<string>;
}

export interface AttemptListResponse {
  "run_id": string;
  "attempts": Array<AttemptSummary>;
  "total": number;
  "truncated"?: boolean;
}

export interface AttemptSummary {
  "attempt_id": string;
  "task_id": string;
  "attempt_number": number;
  "status": string;
  "started_at": string;
  "completed_at"?: string | null;
  "failure_category"?: string | null;
  "failure_message"?: string | null;
  "observation_summary"?: string | null;
  "verifier_status"?: string | null;
  "reviewer_status"?: string | null;
  "retry_evidence"?: RetryEvidenceSummary | null;
}

export interface CancelResponse {
  "run_id": string;
  "status": string;
  "cancellation_requested": boolean;
  "cancellation"?: CancellationLifecycle;
}

export interface CancellationLifecycle {
  "requested"?: boolean;
  "requested_at"?: string | null;
  "reason"?: string | null;
  "propagated_at"?: string | null;
  "propagation_sources"?: Array<string>;
  "provider_cancellation_signalled"?: boolean;
  "provider_cancellation_requested_at"?: string | null;
  "provider_names"?: Array<string>;
  "provider_cancellation_acknowledged"?: boolean;
  "provider_cancellation_acknowledged_at"?: string | null;
  "provider_acknowledgement_source"?: string | null;
  "acknowledged"?: boolean;
  "acknowledged_at"?: string | null;
  "acknowledgement_source"?: string | null;
  "acknowledgement_stage"?: string | null;
  "active_non_interruptible_operation"?: string | null;
  "active_non_interruptible_operations"?: Array<string>;
  "operations_completed_after_request"?: Array<string>;
  "completed_after_cancellation_request"?: boolean;
  "tasks_prevented_from_starting"?: Array<string>;
  "tasks_completed_after_request"?: Array<string>;
  "scheduling_stopped"?: boolean;
  "scheduling_stopped_at"?: string | null;
  "cleanup_completed"?: boolean;
  "cleanup_completed_at"?: string | null;
  "resume_eligible"?: boolean;
  "terminal_reason"?: string | null;
  "revision"?: number;
}

export interface Capabilities {
  "identity": Identity;
  "principal": string;
  "permissions": Array<"read" | "approve" | "repair" | "verify" | "revoke">;
  "workflow"?: "paid-purchase-access/v1";
  "aggregate_serialization": boolean;
  "semantic_receipts": boolean;
  "normal_access_verification": boolean;
  "coordinated_external_payments"?: boolean;
  "receipt_retention"?: "indefinite";
  "compensation"?: "unsupported";
  "maximum_batch": number;
}

export interface CapabilityScope {
  "roots"?: Array<string>;
  "patterns"?: Array<string>;
  "affected_paths"?: Array<string>;
  "executables"?: Array<string>;
  "working_directories"?: Array<string>;
  "network_allowed"?: boolean;
  "network_destinations"?: Array<string>;
  "environment_keys"?: Array<string>;
  "git_operations"?: Array<string>;
  "mcp_servers"?: Array<string>;
}

export interface ChangeListResponse {
  "run_id": string;
  "workspace": string;
  "changes": Array<ChangeSummary>;
  "truncated"?: boolean;
}

export interface ChangeSummary {
  "path": string;
  "status": string;
  "tracked": boolean;
  "additions"?: number | null;
  "deletions"?: number | null;
  "binary"?: boolean;
  "generated"?: boolean;
  "generated_reason"?: string | null;
  "classification": string;
  "task_id"?: string | null;
}

export interface ComparisonCreateRequest {
  "left": string;
  "right": string;
}

export interface ComparisonDifferenceResponse {
  "field": string;
  "left_sha256"?: string | null;
  "right_sha256"?: string | null;
  "category": string;
  "summary": string;
}

export interface ComparisonResponse {
  "comparison_id": string;
  "left_trace_id": string;
  "right_trace_id": string;
  "created_at": string;
  "summary": ComparisonSummaryResponse;
  "categories"?: Array<string>;
  "left_status": string;
  "right_status": string;
  "left_provenance_root"?: string | null;
  "right_provenance_root"?: string | null;
  "spans": Array<SpanComparisonResponse>;
  "after"?: number;
  "next_after"?: number;
  "truncated"?: boolean;
}

export interface ComparisonSummaryResponse {
  "unchanged_spans": number;
  "changed_spans": number;
  "added_spans": number;
  "removed_spans": number;
  "category_counts"?: Record<string, number>;
  "final_status_changed"?: boolean;
  "provenance_root_changed"?: boolean;
}

export interface ConditionalOperation {
  "protocol"?: "syndra.correction/v1";
  "operation_id": string;
  "plan_id": string;
  "workspace_digest": string;
  "identity": Identity;
  "connection_digest": string;
  "policy": ConnectedRepairPolicy;
  "policy_digest": string;
  "purchase_id": string;
  "payment_id": string;
  "expected_revision": number;
  "effect": Effect;
  "logical_effect": string;
  "deadline": string;
  "payload_digest": string;
}

export interface ConnectedApprovalRequest {
  "plan_digest": string;
}

export interface ConnectedExecutionRequest {
  "retry_unknown"?: boolean;
}

export interface ConnectedPlan {
  "plan": TargetPlan;
  "case_id": string;
  "status": string;
  "stopped": boolean;
  "approved": boolean;
  "counts": Record<string, number>;
  "outcomes": Array<RemoteOutcome>;
}

export interface ConnectedPlanRequest {
  "scan_id": string;
  "purchase_ids": Array<string>;
  "workspace_trusted": boolean;
}

export interface ConnectedPlanResponse {
  "result": ConnectedPlan;
}

export interface ConnectedPlansResponse {
  "results": Array<ConnectedPlan>;
}

export interface ConnectedPreview {
  "scan_id": string;
  "case_id": string;
  "connection_id": string;
  "created_at": string;
  "policy": ConnectedRepairPolicy;
  "counts": Record<string, number>;
  "examined": number;
  "offset": number;
  "decisions": Array<Decision>;
}

export interface ConnectedPreviewResponse {
  "preview": ConnectedPreview | null;
}

export interface ConnectedRefreshRequest {
  "connection_id": string;
  "policy": ConnectedRepairPolicy;
  "candidate_ids"?: Array<string> | null;
}

export interface ConnectedRepairPolicy {
  "version"?: "paid-purchase-access/v1";
  "payment_authority"?: "application" | "stripe";
  "access_authority"?: "application";
  "history_authority"?: "application";
  "maximum_age_seconds"?: number;
  "incident_start": string;
  "incident_end": string;
  "maximum_writes"?: number;
  "requests_per_second"?: number;
  "partial_refund"?: "investigate";
  "dispute"?: "do_not_restore";
  "expired_period"?: "investigate";
  "effect"?: "grant_original_period_only";
  "verification"?: "normal_authorization_path";
}

export interface ConnectionManifest {
  "connection_id": string;
  "identity": Identity;
  "destination": string;
  "approved_addresses": Array<string>;
  "private_networks"?: Array<string>;
  "credential_ref": string;
  "revision": number;
  "transport"?: "https" | "disposable_loopback";
  "permissions": Array<"read" | "approve" | "repair" | "verify" | "revoke">;
  "stripe"?: StripeConfiguration | null;
}

export interface ConnectionStatus {
  "manifest": ConnectionManifest;
  "configured": boolean;
  "checked_at"?: string | null;
  "capabilities"?: Capabilities | null;
  "write_ready"?: boolean;
  "reason": string;
}

export interface ContextCandidateSummary {
  "candidate_id": string;
  "relative_path": string;
  "source_hash": string;
  "symbol_id"?: string | null;
  "role": ContextRole;
  "score": number;
  "byte_count": number;
  "estimated_tokens": number;
  "selected"?: boolean;
  "reasons"?: Array<string>;
  "exclusion_reason"?: string | null;
}

export interface ContextPlanSummary {
  "plan_id": string;
  "plan_hash": string;
  "snapshot_id"?: string | null;
  "role": ContextRole;
  "task_hash": string;
  "byte_budget": number;
  "token_budget": number;
  "selected_bytes": number;
  "selected_tokens": number;
  "candidates"?: Array<ContextCandidateSummary>;
  "stale_warning"?: string | null;
  "provider_calls"?: 0;
  "network_calls"?: 0;
}

export type ContextRole = "planner" | "coder" | "verifier" | "reviewer";

export interface DaemonRegistryEntry {
  "daemon_id": string;
  "pid": number;
  "executable": string;
  "process_start_identity": string;
  "host": string;
  "port": number;
  "protocol_version"?: string;
  "agentbus_version": string;
  "started_at": string;
  "heartbeat_at": string;
  "state_database": string;
  "registry_path": string;
  "idle_timeout_seconds"?: number;
  "log_path"?: string | null;
}

export interface Decision {
  "purchase_id": string;
  "disposition": "eligible" | "already_correct" | "subsequent_history" | "conflicted_stale" | "investigation_required";
  "reason": string;
  "state": PurchaseState | null;
  "uncertainty"?: string | null;
}

export interface DemoProof {
  "fixture"?: "purchase-access/v1";
  "broken_handler_granted_access"?: false;
  "fixed_handler_granted_access"?: true;
  "historical_missing_before_fix": number;
  "historical_missing_after_fix": number;
  "before_code": string;
  "after_code": string;
  "provider_calls"?: 0;
}

export interface DemoWorkspaceRequest {
  "profile"?: "python-calculator" | "payment-safety";
}

export interface DemoWorkspaceResponse {
  "profile": "python-calculator" | "payment-safety";
  "execution_profile": "python-calculator-repair" | "payment-safety";
  "workspace": string;
  "task": string;
  "created_files": Array<string>;
  "test_command": Array<string>;
  "network_used"?: boolean;
}

export type DependencyKind = "imports" | "exports" | "calls" | "references" | "inherits" | "implements" | "instantiates" | "reads" | "writes" | "configures" | "tests" | "owns" | "generated_from";

export interface DeterministicProviderOptions {
  "profile"?: "python-calculator" | "python-calculator-repair" | "payment-safety" | "cancellation-two-task" | "tool-safe-read" | "tool-atomic-write" | "tool-source-patch" | "tool-pytest" | "tool-git-diff" | "tool-git-commit" | "tool-delete-approval" | "tool-deny-outside-read" | "tool-deny-credential-read" | "tool-process-timeout" | "tool-process-cancel" | "tool-excessive-output" | "tool-budget-exhaustion" | "tool-local-mcp" | "tool-loop-limit" | "tool-control-acceptance";
  "latency_seconds"?: number;
  "latency_roles"?: Array<"planner" | "coder" | "reviewer" | "summarizer">;
  "failure_kind"?: "output_error" | "timeout" | "service_unavailable";
  "failure_calls"?: Array<number>;
  "failure_roles"?: Array<"planner" | "coder" | "reviewer" | "summarizer">;
}

export type DiagnosticSeverity = "info" | "warning" | "error";

export interface DiffResponse {
  "run_id": string;
  "path"?: string | null;
  "diff": string;
  "truncated"?: boolean;
  "byte_limit": number;
}

export interface DoctorResponse {
  "status": string;
  "checks": Array<Record<string, unknown>>;
}

export interface Effect {
  "account_id": string;
  "feature": string;
  "period_start": string;
  "period_end": string;
  "access_present"?: true;
}

export interface ErrorBody {
  "code": string;
  "message": string;
  "retryable"?: boolean;
  "details"?: Record<string, unknown>;
}

export interface ErrorResponse {
  "error": ErrorBody;
}

export interface EventEnvelope {
  "sequence": number;
  "event_type": string;
  "timestamp": string;
  "run_id"?: string | null;
  "task_id"?: string | null;
  "worker_id"?: string | null;
  "payload"?: Record<string, unknown>;
}

export interface EventListResponse {
  "events": Array<EventEnvelope>;
  "last_sequence"?: number;
}

export interface FileContentResponse {
  "run_id": string;
  "path": string;
  "content": string;
  "revision": "before" | "after";
  "truncated"?: boolean;
}

export interface FixReference {
  "before_revision": string;
  "after_revision": string;
  "review_confirmed": true;
}

export interface GraphEdgeSummary {
  "edge_id": string;
  "kind": DependencyKind;
  "source_id": string;
  "target_id": string;
  "relative_path"?: string | null;
  "confidence": number;
  "resolved": boolean;
  "explanation": string;
}

export interface GraphNodeSummary {
  "node_id": string;
  "node_type": "symbol" | "file" | "module" | "unresolved";
  "label": string;
  "relative_path"?: string | null;
  "project_id"?: string | null;
  "language"?: SourceLanguage | null;
}

export interface HealthResponse {
  "status"?: "ok";
  "protocol_version"?: string;
}

export interface Identity {
  "application": string;
  "tenant": string;
  "environment": "sandbox" | "staging" | "production";
  "configuration_revision": string;
  "protocol"?: "syndra.correction/v1";
}

export interface ImpactResult {
  "result_id": string;
  "snapshot_id"?: string | null;
  "changed_paths"?: Array<string>;
  "changed_symbols"?: Array<string>;
  "direct_dependents"?: Array<string>;
  "transitive_dependents"?: Array<string>;
  "affected_projects"?: Array<string>;
  "affected_public_apis"?: Array<string>;
  "affected_endpoints"?: Array<string>;
  "affected_configurations"?: Array<string>;
  "architecture_crossings"?: Array<string>;
  "ownership_rules"?: Array<string>;
  "integration_hotspots"?: Array<string>;
  "risk": ImpactRisk;
  "confidence": number;
  "uncertainty"?: Array<string>;
  "evidence"?: Array<string>;
  "tests": TestImpactResult;
  "truncated"?: boolean;
}

export type ImpactRisk = "low" | "medium" | "high" | "critical";

export interface IndexDiagnostic {
  "code": string;
  "severity": DiagnosticSeverity;
  "message": string;
  "relative_path"?: string | null;
  "parser_name"?: string | null;
  "recoverable"?: boolean;
  "details"?: Record<string, unknown>;
}

export interface IndexMutationReport {
  "operation": IndexOperationKind;
  "snapshot": IndexSnapshot;
  "status": IndexStatus;
  "operation_id"?: string | null;
  "unchanged"?: boolean;
  "indexed_count": number;
  "reused_count": number;
  "skipped_count": number;
  "deleted_count": number;
  "renamed_count": number;
  "invalidated_count": number;
  "indexed_paths"?: Array<string>;
  "reused_paths"?: Array<string>;
  "skipped_paths"?: Array<string>;
  "deleted_paths"?: Array<string>;
  "invalidated_paths"?: Array<string>;
  "progress_events"?: Array<IndexProgressEvent>;
  "path_reporting_truncated"?: boolean;
  "provider_calls"?: 0;
  "network_calls"?: 0;
}

export type IndexOperationKind = "build" | "update" | "repair";

export interface IndexProgressEvent {
  "operation_id": string;
  "sequence": number;
  "phase": IndexProgressPhase;
  "completed_items": number;
  "total_items": number;
  "relative_path"?: string | null;
  "message": string;
  "dropped_events"?: number;
}

export type IndexProgressPhase = "discovery" | "indexing" | "invalidation" | "persistence" | "completed" | "paused" | "failed";

export interface IndexSnapshot {
  "snapshot_id": string;
  "repository_id": string;
  "workspace_id": string;
  "state": IndexState;
  "created_at": string;
  "completed_at"?: string | null;
  "file_count"?: number;
  "symbol_count"?: number;
  "reference_count"?: number;
  "edge_count"?: number;
  "project_map_hash": string;
  "graph_hash": string;
  "parser_versions"?: Record<string, string>;
  "source_fingerprint": string;
  "diagnostics"?: Array<IndexDiagnostic>;
}

export type IndexState = "absent" | "building" | "current" | "partially_current" | "stale" | "corrupted" | "incompatible" | "paused";

export interface IndexStatus {
  "repository_id": string;
  "workspace_id": string;
  "state": IndexState;
  "snapshot_id"?: string | null;
  "stale_paths"?: Array<string>;
  "indexed_files"?: number;
  "total_files"?: number;
  "message"?: string | null;
  "diagnostics"?: Array<IndexDiagnostic>;
}

export interface IndexVerificationReport {
  "valid": boolean;
  "fresh": boolean;
  "schema_version": number;
  "status": IndexStatus;
  "provider_calls"?: 0;
  "network_calls"?: 0;
}

export interface InfoResponse {
  "protocol_version"?: string;
  "agentbus_version": string;
  "daemon_id": string;
  "pid": number;
  "host": string;
  "port": number;
  "started_at": string;
  "state_database": string;
  "capabilities"?: Array<string>;
}

export interface LanguageSummary {
  "language": SourceLanguage;
  "file_count": number;
  "symbol_count": number;
}

export interface McpConfiguredToolSummary {
  "name": string;
  "namespaced_name": string;
  "capabilities": Array<ToolCapability>;
}

export interface McpServerCheckResponse {
  "server": McpServerSummary;
  "ready": boolean;
  "checked_at": string;
  "diagnostic_timeout_seconds": number;
  "protocol_version"?: string | null;
  "server_name"?: string | null;
  "server_version"?: string | null;
  "capabilities"?: Array<string>;
  "advertised_tools"?: Array<string>;
  "tool_count"?: number;
  "cleanup_completed": boolean;
  "message"?: string | null;
}

export interface McpServerListResponse {
  "servers": Array<McpServerSummary>;
  "total": number;
}

export interface McpServerSummary {
  "server_id": string;
  "transport": "stdio" | "loopback_http";
  "executable_alias"?: string | null;
  "endpoint_host"?: string | null;
  "configured_tools": Array<McpConfiguredToolSummary>;
  "supported_protocol_versions": Array<string>;
  "startup_timeout_seconds": number;
  "request_timeout_seconds": number;
}

export interface ModuleSummary {
  "module_id": string;
  "project_id": string;
  "name": string;
  "qualified_name": string;
  "relative_path": string;
  "language": SourceLanguage;
  "public"?: boolean;
  "symbol_count": number;
}

export interface OwnershipRuleSummary {
  "rule_id": string;
  "pattern": string;
  "owners": Array<string>;
  "source_path": string;
  "confidence": number;
  "explanation": string;
}

export type ProjectKind = "python" | "node" | "java" | "go" | "generic";

export interface ProjectSummary {
  "project_id": string;
  "name": string;
  "kind": ProjectKind;
  "root": string;
  "source_roots"?: Array<string>;
  "test_roots"?: Array<string>;
  "file_count": number;
  "symbol_count": number;
  "languages"?: Array<SourceLanguage>;
}

export interface ProvenanceProviderRouteSummary {
  "role": string;
  "provider": string;
  "model_identifier": string;
  "deployment_identifier"?: string | null;
}

export interface ProvenanceResponse {
  "trace_id": string;
  "run_id": string;
  "generated_at": string;
  "schema_version": number;
  "trace_schema_version": number;
  "agentbus_version": string;
  "operating_system": string;
  "python_version": string;
  "node_version"?: string | null;
  "vscode_version"?: string | null;
  "configuration_fingerprint": string;
  "provider_routes": Array<ProvenanceProviderRouteSummary>;
  "tool_descriptors": Array<ProvenanceToolSummary>;
  "tool_descriptors_truncated"?: boolean;
  "policy_version": string;
  "policy_sha256": string;
  "protocol_hashes"?: Record<string, string>;
  "input_object_count": number;
  "output_object_count": number;
  "generated_artifact_count": number;
  "integrity_object_count": number;
  "task_graph_sha256": string;
  "event_count": number;
  "final_repository_tree_sha256"?: string | null;
  "replayability": string;
  "replayability_reasons"?: Array<string>;
  "integrity_algorithm": string;
  "integrity_root": string;
}

export interface ProvenanceToolSummary {
  "name": string;
  "version": string;
  "protocol_version": string;
  "descriptor_sha256": string;
}

export interface ProviderCheckRequest {
  "provider": "ollama" | "azure" | "deterministic";
  "live_consent"?: boolean;
}

export interface ProviderListResponse {
  "providers": Array<ProviderSummary>;
}

export interface ProviderSummary {
  "name": string;
  "configured": boolean;
  "ready": boolean;
  "configuration_status"?: "valid" | "invalid";
  "check_status"?: "not_checked" | "passed" | "failed";
  "reachable"?: boolean | null;
  "model_available"?: boolean | null;
  "checked_at"?: string | null;
  "model"?: string | null;
  "endpoint_host"?: string | null;
  "message"?: string | null;
}

export interface PurchaseEvidence {
  "purchase_id": string;
  "payment_id": string;
  "tenant_id": string;
  "account_id": string | null;
  "entitlement": string;
  "paid_at": string;
  "payment_state": "paid" | "refunded" | "cancelled" | "unknown";
  "access_present": boolean | null;
  "mapping_verified": boolean;
  "history_complete": boolean;
  "evidence_ids": Array<string>;
  "revision": number;
}

export interface PurchaseState {
  "identity": Identity;
  "purchase_id": string;
  "payment_id": string;
  "account_id": string | null;
  "feature": string;
  "currency": string;
  "amount_minor": number;
  "refunded_minor": number;
  "payment_state": "paid" | "authorized" | "pending" | "failed" | "cancelled" | "unknown";
  "purchased_at": string;
  "period_start": string;
  "period_end": string;
  "access_present": boolean | null;
  "mapping_verified": boolean;
  "history_complete": boolean;
  "disputed": boolean;
  "pending_payment_change": boolean;
  "cancellation": "none" | "period_end" | "immediate";
  "restriction": "none" | "suspended" | "deleted" | "manual_override" | "changed_product";
  "revision": number;
  "observed_at": string;
  "evidence_ids": Array<string>;
  "stripe_customer"?: string | null;
  "stripe_invoice"?: string | null;
  "stripe_subscription"?: string | null;
  "stripe_product"?: string | null;
  "stripe_feature"?: string | null;
}

export interface ReadyHandshake {
  "protocol_version"?: string;
  "host": string;
  "port": number;
  "daemon_id": string;
  "pid": number;
  "agentbus_version": string;
  "registry_path": string;
  "bearer_token": string;
  "token_delivery"?: "parent_process_stdout";
}

export interface Receipt {
  "operation_id": string;
  "payload_digest": string;
  "logical_effect": string;
  "identity": Identity;
  "purchase_id": string;
  "payment_id": string;
  "effect": Effect;
  "outcome": "committed" | "not_applied";
  "reason": "granted" | "already_correct" | "subsequent_history" | "conflict" | "logical_effect_exists";
  "revision": number;
  "committed_at": string;
  "outbox_id": string | null;
}

export interface RegressionFixtureCaptureRequest {
  "include_source_content"?: boolean;
}

export interface RegressionFixtureCaptureResponse {
  "trace_id": string;
  "run_id": string;
  "provenance_root": string;
  "archive_sha256": string;
  "archive_base64": string;
  "source_content_included"?: boolean;
  "source_warning"?: string | null;
  "license_warning"?: string | null;
  "replay_command": string;
  "assertions_validated"?: true;
  "replay_started"?: false;
}

export interface RemoteOutcome {
  "operation_id": string;
  "execution": "queued" | "dispatched" | "not_applied" | "committed" | "outcome_unknown";
  "verification": "not_started" | "pending" | "passed" | "failed" | "superseded";
  "attempts": number;
  "receipt": Receipt | null;
  "verification_evidence": AccessVerification | null;
  "verification_error"?: RemoteVerificationError | null;
}

export interface RemoteVerificationError {
  "code": string;
  "at": string;
}

export interface RepairAccountResponse {
  "purchase_id": string;
  "account_id": string | null;
  "allowed": boolean | null;
  "observed_at": string;
  "message": string;
}

export interface RepairApplyRequest {
  "preview_id": string;
  "preview_fingerprint": string;
  "request_id": string;
  "purchase_ids": Array<string>;
  "confirmation": "APPLY_SELECTED_CORRECTIONS";
}

export interface RepairBatch {
  "request_id": string;
  "case_id": string;
  "preview_id": string;
  "created_at": string;
  "status": "completed" | "needs_attention";
  "selected_count": number;
  "restored_count": number;
  "skipped_count": number;
  "unresolved_count": number;
  "results": Array<RepairResult>;
}

export interface RepairBatchListResponse {
  "batches": Array<RepairBatch>;
}

export interface RepairBatchResponse {
  "batch": RepairBatch;
}

export interface RepairCase {
  "summary": RepairCaseSummary;
  "snapshot": RepairSnapshot;
  "demo_proof"?: DemoProof | null;
}

export interface RepairCaseListResponse {
  "cases": Array<RepairCaseSummary>;
}

export interface RepairCaseResponse {
  "case": RepairCase;
}

export interface RepairCaseSummary {
  "case_id": string;
  "title": string;
  "mode": "local_demo" | "imported_snapshot";
  "created_at": string;
  "coverage_complete": boolean;
  "record_count": number;
  "batch_count"?: number;
}

export interface RepairConnectionResponse {
  "connection": ConnectionStatus;
}

export interface RepairConnectionsResponse {
  "connections": Array<ConnectionStatus>;
}

export interface RepairCounts {
  "total"?: number;
  "repairable"?: number;
  "already_correct"?: number;
  "ineligible"?: number;
  "unresolved"?: number;
  "out_of_scope"?: number;
}

export interface RepairDemoChangeRequest {
  "action": "support_corrects_five" | "refund_one";
}

export interface RepairDemoChangeResponse {
  "affected_count": number;
}

export interface RepairEvent {
  "sequence": number;
  "kind": "created" | "previewed" | "support_corrected" | "refunded" | "applied";
  "created_at": string;
  "affected_count": number;
}

export interface RepairEventListResponse {
  "events": Array<RepairEvent>;
}

export interface RepairExportRequest {
  "preview_id": string;
}

export interface RepairImportRequest {
  "snapshot": RepairSnapshot;
}

export interface RepairObservation {
  "purchase_id": string;
  "tenant_id": string;
  "account_id": string | null;
  "entitlement": string;
  "disposition": "repairable" | "already_correct" | "ineligible" | "unresolved" | "out_of_scope";
  "reason": string;
  "evidence_ids": Array<string>;
  "observed_revision": number;
  "before_access": boolean | null;
  "proposed_access": boolean | null;
}

export interface RepairPackage {
  "format"?: "syndra.repair-package/v1";
  "case_id": string;
  "mode": "local_demo" | "imported_snapshot";
  "snapshot": RepairSnapshot;
  "preview": RepairPreview;
  "batches": Array<RepairBatch>;
  "checksum": string;
}

export interface RepairPackageResponse {
  "package": RepairPackage;
}

export interface RepairPolicy {
  "contract"?: "purchase-access/v1";
  "refunded_access"?: "do_not_restore";
  "cancelled_access"?: "do_not_restore";
  "operation"?: "restore_missing_access";
}

export interface RepairPreview {
  "preview_id": string;
  "case_id": string;
  "fingerprint": string;
  "snapshot_fingerprint": string;
  "observed_at": string;
  "created_at": string;
  "expires_at": string;
  "policy": RepairPolicy;
  "coverage_complete": boolean;
  "counts": RepairCounts;
  "observations": Array<RepairObservation>;
}

export interface RepairPreviewResponse {
  "preview": RepairPreview | null;
}

export interface RepairResult {
  "purchase_id": string;
  "outcome": "restored" | "already_correct" | "ineligible" | "unresolved" | "conflict";
  "reason": string;
  "verified_access": boolean | null;
  "operation_id"?: string | null;
}

export interface RepairSnapshot {
  "format"?: "syndra.purchase-access/v1";
  "title": string;
  "incident_start": string;
  "incident_end": string;
  "observed_at": string;
  "coverage_complete": boolean;
  "fix": FixReference;
  "policy"?: RepairPolicy;
  "purchases": Array<PurchaseEvidence>;
}

export interface ReplayAcceptedResponse {
  "replay_id": string;
  "source_trace_id": string;
  "source_run_id": string;
  "mode": string;
  "status": string;
  "created_at": string;
  "started_at"?: string | null;
  "completed_at"?: string | null;
  "from_span_id"?: string | null;
  "from_checkpoint_id"?: string | null;
  "fork"?: boolean;
  "changed_input_names"?: Array<string>;
  "result_trace_id"?: string | null;
  "comparison_id"?: string | null;
  "isolated"?: boolean;
  "isolation_scope"?: "daemon_managed_temporary_workspace" | null;
  "span_results"?: Array<ReplaySpanResultResponse>;
  "span_results_truncated"?: boolean;
  "diagnostics_truncated"?: boolean;
  "substitutions"?: Array<string>;
  "missing_inputs"?: Array<string>;
  "policy_drift"?: Array<string>;
  "intelligence_drift"?: Array<string>;
  "failure_category"?: string | null;
  "failure_message"?: string | null;
  "provider_calls"?: number;
  "network_calls"?: number;
  "historical_authorizations_validated"?: number;
  "captured_tool_results_reused"?: number;
  "process_dispatches"?: number;
}

export interface ReplayCancelResponse {
  "replay_id": string;
  "status": string;
  "cancellation_requested": boolean;
}

export interface ReplayCreateRequest {
  "mode": "strict" | "offline" | "verify" | "simulate";
  "from_span_id"?: string | null;
  "from_checkpoint_id"?: string | null;
  "fork"?: boolean;
  "changed_inputs"?: Record<string, unknown>;
  "tool_strategies"?: Record<string, "reuse_captured" | "rerun_sandbox" | "simulate_mutation" | "reject">;
  "live_provider_consent"?: boolean;
}

export interface ReplayListResponse {
  "replays": Array<ReplaySessionResponse>;
  "total": number;
  "truncated"?: boolean;
}

export interface ReplaySessionResponse {
  "replay_id": string;
  "source_trace_id": string;
  "source_run_id": string;
  "mode": string;
  "status": string;
  "created_at": string;
  "started_at"?: string | null;
  "completed_at"?: string | null;
  "from_span_id"?: string | null;
  "from_checkpoint_id"?: string | null;
  "fork"?: boolean;
  "changed_input_names"?: Array<string>;
  "result_trace_id"?: string | null;
  "comparison_id"?: string | null;
  "isolated"?: boolean;
  "isolation_scope"?: "daemon_managed_temporary_workspace" | null;
  "span_results"?: Array<ReplaySpanResultResponse>;
  "span_results_truncated"?: boolean;
  "diagnostics_truncated"?: boolean;
  "substitutions"?: Array<string>;
  "missing_inputs"?: Array<string>;
  "policy_drift"?: Array<string>;
  "intelligence_drift"?: Array<string>;
  "failure_category"?: string | null;
  "failure_message"?: string | null;
  "provider_calls"?: number;
  "network_calls"?: number;
  "historical_authorizations_validated"?: number;
  "captured_tool_results_reused"?: number;
  "process_dispatches"?: number;
}

export interface ReplaySpanResultResponse {
  "span_id": string;
  "action": string;
  "succeeded": boolean;
  "summary": string;
  "output_sha256"?: string | null;
  "drift"?: Array<string>;
  "historical_authorization_validated"?: boolean;
  "historical_executable"?: string | null;
  "captured_result_reused"?: boolean;
  "process_dispatched"?: boolean;
}

export interface RepositoryOverview {
  "snapshot_id": string;
  "index_state": IndexState;
  "projects"?: Array<ProjectSummary>;
  "languages"?: Array<LanguageSummary>;
  "modules"?: Array<ModuleSummary>;
  "symbols"?: Array<SymbolSummary>;
  "symbol_kind_counts"?: Record<string, number>;
  "ownership_rules"?: Array<OwnershipRuleSummary>;
  "architecture_boundaries"?: Array<ArchitectureBoundarySummary>;
  "truncated"?: boolean;
  "provider_calls"?: 0;
  "network_calls"?: 0;
}

export interface RepositorySearchReport {
  "snapshot_id": string;
  "index_state": IndexState;
  "query": SearchQuery;
  "results"?: Array<SearchMatch>;
  "provider_calls"?: 0;
  "network_calls"?: 0;
}

export interface ResumeResponse {
  "run_id": string;
  "status": string;
  "resumed": boolean;
}

export interface RetryDiagnosticsSummary {
  "kind": string;
  "summary"?: string;
  "failing_tests"?: Array<string>;
  "exception_details"?: Array<string>;
  "reviewer_issues"?: Array<string>;
  "required_fixes"?: Array<string>;
}

export interface RetryEvidenceSummary {
  "source_attempt_id": string;
  "source_attempt_number": number;
  "failure_category": string;
  "candidate_identity_sha256": string;
  "candidate_tree_id"?: string | null;
  "retained_changed_files"?: Array<string>;
  "diagnostics": RetryDiagnosticsSummary;
  "created_at": string;
  "evidence_sha256": string;
  "source_disposition"?: string | null;
  "mutations_retained"?: boolean | null;
}

export interface RoleModelOverrides {
  "planner"?: string | null;
  "coder"?: string | null;
  "reviewer"?: string | null;
  "summarizer"?: string | null;
}

export interface RunAcceptedResponse {
  "run_id": string;
  "status": string;
  "workspace": string;
  "created_at": string;
}

export interface RunActionRequest {
  "reason"?: string | null;
}

export interface RunCreateRequest {
  "submission_key"?: string | null;
  "task": string;
  "workspace": string;
  "provider"?: "ollama" | "azure" | "deterministic";
  "fallback_provider"?: "ollama" | "azure" | "deterministic" | null;
  "workflow"?: WorkflowMode;
  "durable"?: boolean;
  "parallel"?: boolean;
  "max_workers"?: number;
  "role_models"?: RoleModelOverrides;
  "deterministic"?: DeterministicProviderOptions;
  "tool_budget"?: ToolResourceBudget;
  "fallback_enabled"?: boolean;
  "live_provider_consent"?: boolean;
  "create_pr"?: boolean;
  "commit_changes"?: boolean;
  "keep_worktrees"?: boolean;
  "retry_limit"?: number;
  "tags"?: Array<string>;
  "metadata"?: Record<string, unknown>;
}

export interface RunListResponse {
  "runs": Array<RunSummary>;
  "total": number;
  "next_cursor"?: string | null;
}

export interface RunReplayabilityResponse {
  "trace_id": string;
  "run_id": string;
  "level": string;
  "replayable_offline": boolean;
  "reasons"?: Array<string>;
  "missing_input_hashes"?: Array<string>;
  "missing_inputs_truncated"?: boolean;
  "live_provider_consent_required"?: boolean;
  "spans": Array<SpanReplayabilityResponse>;
  "after_sequence"?: number;
  "next_sequence"?: number;
  "truncated"?: boolean;
}

export interface RunReportResponse {
  "run_id": string;
  "status": string;
  "report": Record<string, unknown>;
  "cancellation"?: CancellationLifecycle;
}

export interface RunSummary {
  "run_id": string;
  "status": string;
  "workflow": string;
  "workspace": string;
  "original_task": string;
  "created_at": string;
  "updated_at": string;
  "completed_at"?: string | null;
  "verifier_status"?: string | null;
  "reviewer_status"?: string | null;
  "failure_reason"?: string | null;
  "changed_files"?: Array<string>;
  "version": number;
  "cancellation"?: CancellationLifecycle;
}

export interface SchedulerResponse {
  "run_id": string;
  "configured_max_workers": number;
  "parallel_enabled": boolean;
  "workers_used"?: Array<string>;
  "current_leases"?: Array<Record<string, unknown>>;
  "expired_leases"?: Array<Record<string, unknown>>;
  "integration_order"?: Array<string>;
  "integration_conflicts"?: Array<Record<string, unknown>>;
  "cancellation"?: CancellationLifecycle;
}

export interface SearchMatch {
  "rank": number;
  "score": number;
  "relative_path": string;
  "source_hash": string;
  "project_id"?: string | null;
  "symbol"?: SymbolSummary | null;
  "dependency_path"?: Array<string>;
  "stale"?: boolean;
  "matched_terms"?: Array<string>;
  "score_components"?: Record<string, number>;
  "explanation": string;
}

export interface SearchQuery {
  "text": string;
  "project_ids"?: Array<string>;
  "languages"?: Array<SourceLanguage>;
  "symbol_kinds"?: Array<SymbolKind>;
  "path_prefixes"?: Array<string>;
  "test_only"?: boolean;
  "limit"?: number;
  "offset"?: number;
}

export type SourceLanguage = "python" | "typescript" | "javascript" | "java" | "go" | "json" | "yaml" | "toml" | "markdown" | "text" | "unknown";

export interface SpanComparisonResponse {
  "semantic_key": string;
  "left_span_id"?: string | null;
  "right_span_id"?: string | null;
  "unchanged": boolean;
  "categories"?: Array<string>;
  "differences"?: Array<ComparisonDifferenceResponse>;
}

export interface SpanReplayabilityResponse {
  "span_id": string;
  "span_type": string;
  "level": string;
  "reasons": Array<string>;
  "required_input_count": number;
  "missing_input_hashes"?: Array<string>;
  "substitution_kinds"?: Array<string>;
  "requires_isolated_workspace"?: boolean;
  "live_provider_consent_required"?: boolean;
}

export interface StripeConfiguration {
  "credential_ref": string;
  "platform_account": string;
  "connected_account"?: string | null;
  "livemode": boolean;
  "api_version"?: "2026-08-26.dahlia";
  "use_entitlements"?: boolean;
}

export interface StudioLaunchRequest {
  "run_id"?: string | null;
}

export interface StudioLaunchResponse {
  "launch_url": string;
  "expires_in_seconds"?: 30;
}

export type SymbolKind = "module" | "package" | "namespace" | "class" | "interface" | "enum" | "record" | "function" | "method" | "constructor" | "field" | "property" | "variable" | "constant" | "type_alias" | "endpoint" | "test" | "configuration_unit";

export interface SymbolSummary {
  "symbol_id": string;
  "name": string;
  "qualified_name": string;
  "kind": SymbolKind;
  "language": SourceLanguage;
  "relative_path": string;
  "start_line": number;
  "end_line": number;
  "project_id"?: string | null;
  "module_id"?: string | null;
  "signature"?: string | null;
  "exported"?: boolean;
  "test"?: boolean;
  "endpoint"?: string | null;
  "confidence": number;
}

export interface TargetPlan {
  "plan_id": string;
  "identity": Identity;
  "connection_digest": string;
  "workspace_digest": string;
  "policy_digest": string;
  "expires_at": string;
  "operations": Array<ConditionalOperation>;
  "maximum_writes": number;
  "digest": string;
}

export interface TaskListResponse {
  "run_id": string;
  "tasks": Array<TaskSummary>;
}

export interface TaskSummary {
  "task_id": string;
  "title": string;
  "description": string;
  "status": string;
  "position": number;
  "dependencies"?: Array<string>;
  "expected_outputs"?: Array<string>;
  "done_criteria"?: Array<string>;
  "assigned_role": string;
  "risk": string;
  "attempts": number;
  "worker_id"?: string | null;
  "provider"?: string | null;
  "model"?: string | null;
  "failure_category"?: string | null;
  "failure_message"?: string | null;
  "verifier_status"?: string | null;
  "reviewer_status"?: string | null;
  "created_at": string;
  "updated_at": string;
}

export interface TestImpactResult {
  "result_id": string;
  "selected_tests"?: Array<string>;
  "mandatory_tests"?: Array<string>;
  "optional_tests"?: Array<string>;
  "full_suite_recommended"?: boolean;
  "confidence": number;
  "evidence"?: Array<string>;
  "escalation_reasons"?: Array<string>;
}

export interface ToolArtifact {
  "artifact_id": string;
  "kind": ToolArtifactKind;
  "relative_path"?: string | null;
  "media_type"?: string;
  "size_bytes": number;
  "sha256": string;
  "truncated"?: boolean;
  "safe_metadata"?: Record<string, unknown>;
}

export type ToolArtifactKind = "file" | "diff" | "report" | "test_result" | "process_output" | "metadata";

export interface ToolAuditEntryResponse {
  "audit_sequence": number;
  "record": ToolAuditRecord;
}

export interface ToolAuditListResponse {
  "run_id": string;
  "records": Array<ToolAuditEntryResponse>;
  "after_sequence"?: number;
  "next_sequence"?: number;
  "truncated"?: boolean;
}

export interface ToolAuditRecord {
  "audit_id": string;
  "invocation_id": string;
  "invocation_revision": number;
  "run_id": string;
  "task_id": string;
  "tool_name": string;
  "tool_version": ToolVersion;
  "protocol_version"?: string;
  "caller_role": string;
  "capabilities": Array<ToolCapability>;
  "policy_decision": ToolPolicyDecision;
  "approval_id"?: string | null;
  "arguments_sha256": string;
  "affected_resource_hashes"?: Record<string, string>;
  "started_at"?: string | null;
  "completed_at"?: string | null;
  "cancellation"?: ToolCancellationSnapshot;
  "timed_out"?: boolean;
  "resource_usage"?: ToolResourceUsage;
  "artifacts"?: Array<ToolArtifact>;
  "outcome": ToolInvocationStatus;
  "error_category"?: ToolErrorCategory | null;
  "created_at"?: string;
}

export interface ToolCancellationSnapshot {
  "requested"?: boolean;
  "revision"?: number;
  "requested_at"?: string | null;
  "signal_sent"?: boolean;
  "acknowledged"?: boolean;
  "process_terminated"?: boolean;
  "operation_completed_after_request"?: boolean;
  "cleanup_completed"?: boolean;
  "reason"?: string | null;
}

export interface ToolCapability {
  "name": ToolCapabilityName;
  "scope"?: CapabilityScope;
}

export type ToolCapabilityName = "filesystem.read" | "filesystem.write" | "filesystem.create" | "filesystem.delete" | "filesystem.rename" | "process.execute" | "process.network" | "git.read" | "git.write" | "git.commit" | "git.branch" | "git.worktree" | "test.execute" | "package.install" | "environment.read_safe" | "mcp.connect" | "mcp.invoke";

export interface ToolDescriptorDetail {
  "name": string;
  "version": ToolVersion;
  "protocol_version": string;
  "description": string;
  "capabilities": Array<ToolCapability>;
  "safety": string;
  "idempotent": boolean;
  "supports_cancellation": boolean;
  "maximum_timeout_seconds": number;
  "argument_schema": Record<string, unknown>;
  "output_schema": Record<string, unknown>;
}

export interface ToolDescriptorSummary {
  "name": string;
  "version": ToolVersion;
  "protocol_version": string;
  "description": string;
  "capabilities": Array<ToolCapability>;
  "safety": string;
  "idempotent": boolean;
  "supports_cancellation": boolean;
  "maximum_timeout_seconds": number;
}

export interface ToolError {
  "category": ToolErrorCategory;
  "code": string;
  "message": string;
  "retryable"?: boolean;
  "safe_metadata"?: Record<string, unknown>;
}

export type ToolErrorCategory = "validation" | "policy_denied" | "approval_required" | "approval_invalid" | "cancelled" | "timed_out" | "resource_exhausted" | "filesystem" | "process" | "git" | "mcp" | "protocol" | "internal";

export interface ToolInvocationCancelRequest {
  "reason"?: string | null;
}

export interface ToolInvocationCancelResponse {
  "run_id": string;
  "invocation_id": string;
  "invocation_status": string;
  "run_cancellation_requested": boolean;
  "cancellation"?: CancellationLifecycle;
}

export interface ToolInvocationDetail {
  "invocation_sequence": number;
  "invocation_id": string;
  "invocation_revision": number;
  "run_id": string;
  "task_id": string;
  "tool_name": string;
  "tool_version": ToolVersion;
  "protocol_version": string;
  "caller_role": string;
  "status": string;
  "capabilities": Array<ToolCapability>;
  "policy_decision"?: ToolPolicyDecision | null;
  "approval_id"?: string | null;
  "resource_budget": ToolResourceBudget;
  "resource_usage": ToolResourceUsage;
  "cancellation": ToolCancellationSnapshot;
  "error_category"?: string | null;
  "error_message"?: string | null;
  "requested_at": string;
  "started_at"?: string | null;
  "completed_at"?: string | null;
  "updated_at": string;
  "workspace": string;
  "worktree": string;
  "arguments_sha256": string;
  "capability_fingerprint": string;
  "idempotency_key_sha256"?: string | null;
  "process_slot"?: boolean;
  "result"?: ToolResult | null;
}

export interface ToolInvocationListResponse {
  "run_id": string;
  "invocations": Array<ToolInvocationSummary>;
  "after_sequence"?: number;
  "next_sequence"?: number;
  "truncated"?: boolean;
}

export type ToolInvocationStatus = "requested" | "awaiting_approval" | "running" | "succeeded" | "failed" | "denied" | "cancelled" | "timed_out";

export interface ToolInvocationSummary {
  "invocation_sequence": number;
  "invocation_id": string;
  "invocation_revision": number;
  "run_id": string;
  "task_id": string;
  "tool_name": string;
  "tool_version": ToolVersion;
  "protocol_version": string;
  "caller_role": string;
  "status": string;
  "capabilities": Array<ToolCapability>;
  "policy_decision"?: ToolPolicyDecision | null;
  "approval_id"?: string | null;
  "resource_budget": ToolResourceBudget;
  "resource_usage": ToolResourceUsage;
  "cancellation": ToolCancellationSnapshot;
  "error_category"?: string | null;
  "error_message"?: string | null;
  "requested_at": string;
  "started_at"?: string | null;
  "completed_at"?: string | null;
  "updated_at": string;
}

export interface ToolLimitUsage {
  "requested"?: number | number | null;
  "supported": boolean;
  "enforced": boolean;
  "observed"?: number | number | null;
  "diagnostic"?: string | null;
}

export interface ToolListResponse {
  "tools": Array<ToolDescriptorSummary>;
  "total": number;
}

export interface ToolPolicyDecision {
  "outcome": ToolPolicyOutcome;
  "rule_id": string;
  "reason": string;
  "invocation_id": string;
  "invocation_revision": number;
  "capability_fingerprint": string;
  "arguments_sha256": string;
  "constraints"?: Array<ToolCapability>;
  "evaluated_at"?: string;
  "safe_metadata"?: Record<string, unknown>;
}

export interface ToolPolicyEvaluationRequest {
  "run_id": string;
  "task_id": string;
  "tool_name": string;
  "arguments"?: Record<string, unknown>;
  "expected_capabilities"?: Array<ToolCapabilityName>;
  "caller_role"?: "planner" | "coder" | "verifier" | "reviewer";
  "workspace_trusted"?: boolean;
  "provider_consented"?: boolean;
  "timeout_seconds"?: number | null;
  "resource_budget"?: ToolResourceBudget;
  "invocation_revision"?: number;
}

export interface ToolPolicyEvaluationResponse {
  "diagnostic_only"?: true;
  "persisted"?: false;
  "decision": ToolPolicyDecision;
  "required_capabilities": Array<ToolCapability>;
}

export type ToolPolicyOutcome = "allow" | "deny" | "require_approval" | "allow_with_constraints";

export interface ToolPolicyResponse {
  "policy_id"?: "agentbus-default-v1";
  "outcomes": Array<string>;
  "configuration": Record<string, unknown>;
  "rules": Array<Record<string, string>>;
}

export interface ToolResourceBudget {
  "wall_clock_seconds"?: number;
  "stdout_bytes"?: number;
  "stderr_bytes"?: number;
  "combined_output_bytes"?: number;
  "artifact_bytes"?: number;
  "child_processes"?: number;
  "concurrent_processes"?: number;
  "invocations_per_task"?: number;
  "invocations_per_run"?: number;
  "file_mutations"?: number;
  "total_written_bytes"?: number;
  "maximum_file_bytes"?: number;
  "memory_bytes"?: number | null;
  "cpu_seconds"?: number | null;
}

export interface ToolResourceUsage {
  "wall_clock_seconds"?: number;
  "stdout_bytes"?: number;
  "stderr_bytes"?: number;
  "artifact_bytes"?: number;
  "child_processes"?: number;
  "file_mutations"?: number;
  "written_bytes"?: number;
  "memory_bytes"?: number | null;
  "cpu_seconds"?: number | null;
  "limits"?: Record<string, ToolLimitUsage>;
}

export interface ToolResult {
  "invocation_id": string;
  "invocation_revision": number;
  "status": ToolInvocationStatus;
  "structured_output"?: Record<string, unknown>;
  "stdout"?: string;
  "stderr"?: string;
  "stdout_truncated"?: boolean;
  "stderr_truncated"?: boolean;
  "artifacts"?: Array<ToolArtifact>;
  "error"?: ToolError | null;
  "exit_code"?: number | null;
  "duration_seconds"?: number;
  "timed_out"?: boolean;
  "cancellation"?: ToolCancellationSnapshot;
  "resource_usage"?: ToolResourceUsage;
  "policy_decision": ToolPolicyDecision;
  "approval_id"?: string | null;
  "safe_diagnostic_metadata"?: Record<string, unknown>;
}

export interface ToolVersion {
  "major": number;
  "minor"?: number;
  "patch"?: number;
}

export interface TraceArchiveExportResponse {
  "trace_id": string;
  "run_id": string;
  "provenance_root": string;
  "archive_sha256": string;
  "archive_base64": string;
  "source_content_included"?: boolean;
}

export interface TraceArchiveImportRequest {
  "archive_base64": string;
  "allow_source_content"?: boolean;
}

export interface TraceArchiveImportResponse {
  "trace_id": string;
  "run_id": string;
  "provenance_root": string;
  "archive_sha256": string;
  "objects_imported": boolean;
  "replay_started"?: false;
}

export interface TraceArtifactSummary {
  "artifact_id": string;
  "artifact_type": string;
  "identifier": string;
  "sha256"?: string | null;
  "byte_length"?: number | null;
  "media_type"?: string | null;
}

export interface TraceCheckpointSummary {
  "checkpoint_id": string;
  "span_id": string;
  "sequence": number;
  "label": string;
  "replayable": boolean;
  "created_at": string;
}

export interface TraceFailureSummary {
  "category": string;
  "message": string;
  "retryable"?: boolean;
}

export interface TraceLinkSummary {
  "link_type": string;
  "trace_id": string;
  "span_id"?: string | null;
}

export interface TraceResponse {
  "trace_id": string;
  "run_id": string;
  "root_span_id": string;
  "schema_version": number;
  "status": string;
  "created_at": string;
  "completed_at"?: string | null;
  "span_count": number;
  "event_count": number;
  "checkpoint_count": number;
  "link_count"?: number;
  "checkpoints"?: Array<TraceCheckpointSummary>;
  "checkpoints_truncated"?: boolean;
  "replay_id"?: string | null;
  "source_trace_id"?: string | null;
  "replay_mode"?: string | null;
  "providerless"?: boolean | null;
}

export interface TraceSpanDetailResponse {
  "trace_id": string;
  "span_id": string;
  "parent_span_id"?: string | null;
  "run_id": string;
  "task_id"?: string | null;
  "worker_id"?: string | null;
  "invocation_id"?: string | null;
  "span_type": string;
  "name": string;
  "sequence": number;
  "started_at": string;
  "ended_at"?: string | null;
  "status": string;
  "input_count"?: number;
  "output_count"?: number;
  "artifact_count"?: number;
  "failure"?: TraceFailureSummary | null;
  "inputs"?: Array<TraceValueReferenceSummary>;
  "outputs"?: Array<TraceValueReferenceSummary>;
  "policy_decision_references"?: Array<string>;
  "approval_references"?: Array<string>;
  "artifacts"?: Array<TraceArtifactSummary>;
  "links"?: Array<TraceLinkSummary>;
  "cancellation_state"?: Record<string, unknown>;
  "resource_usage"?: Record<string, unknown>;
  "attributes"?: Record<string, unknown>;
}

export interface TraceSpanListResponse {
  "trace_id": string;
  "run_id": string;
  "spans": Array<TraceSpanSummary>;
  "after_sequence"?: number;
  "next_sequence"?: number;
  "truncated"?: boolean;
}

export interface TraceSpanSummary {
  "trace_id": string;
  "span_id": string;
  "parent_span_id"?: string | null;
  "run_id": string;
  "task_id"?: string | null;
  "worker_id"?: string | null;
  "invocation_id"?: string | null;
  "span_type": string;
  "name": string;
  "sequence": number;
  "started_at": string;
  "ended_at"?: string | null;
  "status": string;
  "input_count"?: number;
  "output_count"?: number;
  "artifact_count"?: number;
  "failure"?: TraceFailureSummary | null;
}

export interface TraceValueReferenceSummary {
  "reference_id": string;
  "name": string;
  "sha256": string;
  "media_type": string;
  "byte_length": number;
  "redacted"?: boolean;
  "required_for_replay"?: boolean | null;
  "replayable"?: boolean | null;
}

export interface TraceVerificationResponse {
  "trace_id": string;
  "run_id": string;
  "provenance_root": string;
  "object_count": number;
  "protocol_drift"?: Array<string>;
  "valid"?: boolean;
  "provider_calls"?: 0;
  "network_calls"?: 0;
}

export interface UsageResponse {
  "run_id": string;
  "requests"?: number;
  "input_tokens"?: number;
  "output_tokens"?: number;
  "total_tokens"?: number;
  "retries"?: number;
  "fallbacks"?: number;
  "latency_seconds"?: number;
  "routes"?: Array<Record<string, unknown>>;
}

export type WorkflowMode = "single" | "multi";

export interface WorkspaceContextPlanRequest {
  "task": string;
  "role"?: "planner" | "coder" | "verifier" | "reviewer";
  "projects"?: Array<string>;
  "changed_paths"?: Array<string>;
  "byte_budget"?: number;
  "token_budget"?: number;
  "include_evidence"?: boolean;
}

export interface WorkspaceContextPlanResponse {
  "workspace_id": string;
  "result": ContextPlanSummary;
}

export interface WorkspaceGraphResponse {
  "workspace_id": string;
  "snapshot_id": string;
  "index_state": string;
  "direction": "dependencies" | "dependents";
  "subject": SymbolSummary;
  "nodes"?: Array<GraphNodeSummary>;
  "edges"?: Array<GraphEdgeSummary>;
  "offset": number;
  "limit": number;
  "total_edges": number;
  "next_offset"?: number | null;
  "maximum_depth_reached": number;
  "truncated"?: boolean;
  "provider_calls"?: 0;
  "network_calls"?: 0;
}

export interface WorkspaceImpactRequest {
  "subjects": Array<string>;
  "projects"?: Array<string>;
  "languages"?: Array<SourceLanguage>;
  "max_depth"?: number;
  "max_nodes"?: number;
  "include_evidence"?: boolean;
}

export interface WorkspaceImpactResponse {
  "workspace_id": string;
  "result": ImpactResult;
  "provider_calls"?: 0;
  "network_calls"?: 0;
}

export interface WorkspaceIndexActionRequest {
  "workspace_trusted"?: boolean;
}

export interface WorkspaceIndexAttachRequest {
  "workspace": string;
}

export interface WorkspaceIndexCancellationResponse {
  "workspace_id": string;
  "repository_id": string;
  "cancellation_requested": boolean;
  "operation_id"?: string | null;
  "operation_state"?: string | null;
  "provider_calls"?: 0;
  "network_calls"?: 0;
}

export interface WorkspaceIndexCreateRequest {
  "workspace": string;
  "workspace_trusted"?: boolean;
}

export interface WorkspaceIndexMutationResponse {
  "workspace_id": string;
  "repository_id": string;
  "result": IndexMutationReport;
}

export interface WorkspaceIndexStatusResponse {
  "workspace_id": string;
  "repository_id": string;
  "status": IndexStatus;
  "overview"?: RepositoryOverview | null;
  "provider_calls"?: 0;
  "network_calls"?: 0;
}

export interface WorkspaceIndexVerificationResponse {
  "workspace_id": string;
  "repository_id": string;
  "result": IndexVerificationReport;
}

export interface WorkspaceSearchRequest {
  "query": string;
  "projects"?: Array<string>;
  "languages"?: Array<SourceLanguage>;
  "symbol_kinds"?: Array<SymbolKind>;
  "path_prefixes"?: Array<string>;
  "test_only"?: boolean;
  "offset"?: number;
  "limit"?: number;
  "include_evidence"?: boolean;
}

export interface WorkspaceSearchResponse {
  "workspace_id": string;
  "report": RepositorySearchReport;
}

export interface WorkspaceSymbolResponse {
  "workspace_id": string;
  "snapshot_id": string;
  "index_state": string;
  "symbol": SymbolSummary;
  "provider_calls"?: 0;
  "network_calls"?: 0;
}

export interface WorkspaceTestsResponse {
  "workspace_id": string;
  "result": TestImpactResult;
  "provider_calls"?: 0;
  "network_calls"?: 0;
}

export interface WorkspaceValidationRequest {
  "workspace": string;
  "require_git"?: boolean;
}

export interface WorkspaceValidationResponse {
  "valid": boolean;
  "workspace": string;
  "git_top_level"?: string | null;
  "is_git_repository"?: boolean;
  "message"?: string | null;
}

export interface WorktreeListResponse {
  "run_id": string;
  "worktrees": Array<WorktreeSummary>;
}

export interface WorktreeSummary {
  "worktree_id": string;
  "task_id"?: string | null;
  "path": string;
  "branch"?: string | null;
  "status": string;
  "retained"?: boolean;
}
