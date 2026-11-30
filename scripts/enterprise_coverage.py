"""Generate implementation coverage from a Git revision and executed test reports."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
RELEASE_BASELINE = "a6bf56ea14fe8343c5c9a3d0824161bfea0bb5bf"
PREVIEW_BASELINE = "013330143a30e049d7fa6baba7bdf3fb3a72672a"
COMPLETION_START = "b5577f8b6e02fcec10ac62eb4a25b32b775b69fb"
SOURCE = "agentbus/enterprise/"
TEST = "tests/enterprise/"
UI = "studio/src/enterprise/"

FEATURES = (
    ("OIDC PKCE session and deprovisioning boundary", (SOURCE + "browser_identity.py", SOURCE + "migrations/004_browser_identity.sql",
      UI + "EnterpriseStudio.tsx", TEST + "test_browser_identity.py"),
     ("/v1/browser/login", "/v1/browser/callback", "/v1/browser/logout"),
     ("test_browser_code_flow_binds_membership_and_revokes_on_deprovision",)),
    ("SCIM Users, Groups and delegated workload credentials", (SOURCE + "scim.py", SOURCE + "scim_storage.py",
      SOURCE + "migrations/005_scim_directory.sql", UI + "DirectoryAdmin.tsx", TEST + "test_scim.py"),
     ("/scim/v2/Users", "/scim/v2/Groups", "/v1/directory/credentials"),
     ("test_scim_user_filters_projection_versioning_and_delete", "test_scim_group_memberships_are_versioned_atomic_and_tenant_scoped",
      "test_scim_delegated_credential_binding_and_revocation")),
    ("Project and environment restrictions on agents and approvals", (SOURCE + "scopes.py", SOURCE + "actions.py",
      SOURCE + "migrations/009_project_access.sql", UI + "Enforcement.tsx", TEST + "test_project_access.py"),
     ("/v1/members/{principal_id}/resource-scope", "/v1/agents", "/v1/actions/{action_id}/approvals"),
     ("test_project_access_filters_actions_and_invalidates_moved_approver",)),
    ("Conditional dispatch budget and emergency lockdown", (SOURCE + "enforcement.py", SOURCE + "migrations/008_dispatch_budgets.sql",
      UI + "Enforcement.tsx", TEST + "test_action_recovery.py"),
     ("/v1/dispatch-budgets", "/v1/security/lockdown"),
     ("test_lockdown_and_intersecting_dispatch_budgets",)),
    ("Verified PostgreSQL recovery and uncertainty handling", (SOURCE + "actions.py", SOURCE + "reconciliation.py",
      SOURCE + "runtime/worker.py", SOURCE + "migrations/007_action_recovery.sql", TEST + "test_action_recovery.py"),
     ("/v1/actions/{action_id}/receipt", "/v1/actions/{action_id}/execute"),
     ("test_worker_reconciles_committed_counter_after_observer_failure", "test_overdue_unobserved_dispatch_stays_uncertain")),
    ("Legal holds and independently signed audit checkpoints", (SOURCE + "audit_retention.py", SOURCE + "audit_witness.py",
      SOURCE + "migrations/006_audit_retention.sql", UI + "AuditAdministration.tsx", TEST + "test_retention.py"),
     ("/v1/audit/holds", "/v1/audit/anchor-challenge", "/v1/audit/anchors", "/v1/audit/retention/sweep"),
     ("test_external_process_witness_retains_append_history_and_rejects_a_conflict",
      "test_retirement_honors_legal_holds_and_preserves_verifiable_audit_exports", "test_retention_and_hold_race_has_a_single_winner")),
    ("Subscription expiry, dispatch metering and agent entitlements", (SOURCE + "billing.py",
      SOURCE + "migrations/010_dispatch_entitlements.sql", UI + "Enforcement.tsx", TEST + "test_dispatch_entitlements.py"),
     ("/v1/billing",), ("test_subscription_blocks_expired_trials_and_meters_winning_dispatch",)),
    ("MCP HTTP and stdio interoperability, gated calls and connection pooling", (SOURCE + "gateway/__init__.py", SOURCE + "gateway/upstream.py",
      SOURCE + "gateway_binding.py", SOURCE + "gateway/stdio.py", TEST + "test_gateway.py"),
     (), ("test_official_mcp_sdk_across_independent_network_peers", "test_real_mcp_gate_and_postgres_actions",
          "test_upstream_connection_reuse_excludes_response_cookies", "test_official_mcp_stdio_negotiates_and_calls_the_guarded_gateway")),
    ("Persistent queue leases, priority, cancellation and recovery", (SOURCE + "runtime/store.py",
      SOURCE + "runtime/worker.py", TEST + "test_runtime.py"),
     ("/v1/runtime/jobs", "/v1/runtime/jobs/{job_id}/cancel"),
     ("test_runtime_worker_process_recovery_and_tenant_isolation", "test_runtime_queue_concurrency_pause_and_priority",
      "test_runtime_uncertain_effect_is_never_replayed")),
    ("Versioned policy and multi-stage approvals", (SOURCE + "policy.py", SOURCE + "actions.py",
      UI + "Policies.tsx", TEST + "test_control_plane.py"),
     ("/v1/policies", "/v1/actions/{action_id}/approvals"),
     ("test_governed_counter_approvals_revocation_and_persistence",)),
    ("Git reference and pinned HTTP document observations", (SOURCE + "observations.py", SOURCE + "actions.py",
      TEST + "test_control_plane.py"),
     ("/v1/actions/{action_id}/execute", "/v1/actions/{action_id}/receipt"),
     ("test_registered_git_and_http_read_only_observers",)),
    ("Connected repair verification through normal access", (SOURCE + "observations.py",
      "agentbus/repair/live/transport.py", TEST + "test_connected_repair.py"),
     ("/v1/actions/{action_id}/execute", "/v1/actions/{action_id}/receipt"),
     ("test_connected_repair_observes_verified_access_and_later_refund",)),
    ("Tenant-scoped SIEM paging with raw details omitted", (SOURCE + "operations.py", SOURCE + "evidence.py",
      UI + "views.tsx", TEST + "test_retention.py"),
     ("/v1/security/siem-export",),
     ("test_siem_pagination_is_tenant_scoped_and_excludes_raw_event_details",)),
    ("W3C trace correlation from API through PostgreSQL into an OTLP worker", (SOURCE + "telemetry.py",
      SOURCE + "runtime/store.py", SOURCE + "runtime/worker.py", SOURCE + "migrations/011_runtime_trace.sql",
      TEST + "test_runtime.py"), ("/v1/runtime/jobs",),
     ("test_runtime_trace_crosses_postgres_and_independent_otlp_worker",)),
    ("A2A 1.0 JSON-RPC message dispatch through tenant approvals", (SOURCE + "a2a.py", SOURCE + "sdk.py",
      TEST + "test_a2a.py"), ("/v1/actions/{action_id}/dispatch", "/v1/actions/{action_id}/complete"),
     ("test_official_a2a_peer_is_gated_by_approval_and_records_only_hashes",)),
    ("Versioned DAGs, worker pools, exact approvals and requester revalidation",
     (SOURCE + "runtime/workflows.py", SOURCE + "runtime/workflow_state.py", SOURCE + "runtime/store.py",
      SOURCE + "migrations/012_workflows.sql", SOURCE + "migrations/019_workflow_authority.sql",
      UI + "WorkflowAdministration.tsx", TEST + "test_workflows.py"),
     ("/v1/runtime/workflow-definitions/{definition_id}", "/v1/runtime/workflow-runs/{run_id}",
      "/v1/runtime/workflow-runs/{run_id}/steps/{step_id}/approval", "/v1/runtime/workers"),
     ("test_two_worker_pools_recover_interrupted_dag_and_pin_revision",
      "test_workflow_admission_failure_and_propagated_cancellation",
      "test_workflow_claim_rechecks_live_approval_and_isolates_fingerprints",
      "test_workflows_stop_after_deadline_and_live_authority_changes",
      "test_pinned_workflow_preserves_the_canonical_number_representation")),
    ("Distributed MCP quota and bounded backpressure",
     (SOURCE + "gateway/circuit.py", SOURCE + "gateway_binding.py",
      SOURCE + "migrations/013_gateway_request_windows.sql", TEST + "test_gateway_scaling.py",
      TEST + "test_gateway_load.py", "scripts/enterprise_mixed_load.py"),
     ("/v1/gateway/connectors",),
     ("test_shared_quota_survives_restart_and_partitions_by_tenant_and_connector",
      "test_quota_uses_stricter_limit_until_window_rolls")),
    ("Live MCP progress and disconnect reconciliation",
     (SOURCE + "gateway/stream.py", SOURCE + "gateway/upstream.py", TEST + "test_gateway_progress.py"), (),
     ("test_official_mcp_client_and_server_exchange_live_progress",
      "test_live_progress_exact_tokens_redaction_and_preserved_admission",
      "test_disconnect_closes_upstream_and_persists_uncertainty",
      "test_slow_downstream_writes_abort_the_response_and_release_admission")),
    ("SIEM delivery, dead letters and tenant incident escalation",
     (SOURCE + "siem_delivery.py", SOURCE + "siem_worker.py", SOURCE + "operations.py",
      SOURCE + "migrations/014_siem_delivery.sql", SOURCE + "migrations/018_alert_escalations.sql",
      UI + "SiemDelivery.tsx", TEST + "test_siem_delivery.py", TEST + "test_alert_escalation.py"),
     ("/v1/security/alerts/{alert_id}/escalate", "/v1/security/siem/collectors",
      "/v1/security/siem/collectors/{collector_id}/deliveries/{sequence}/retry"),
     ("test_siem_isolation_atomic_enqueue_retry_and_dead_letter",
      "test_siem_concurrent_claim_fencing_and_exhausted_recovery",
      "test_standalone_worker_drains_to_a_real_collector",
      "test_escalation_winner_is_shared_across_replicas_and_sent_to_siem",
      "test_investigation_distinguishes_dispatch_trace_and_revalidates_assignment",
      "test_failed_escalation_rolls_back_incident_audit_and_outbox")),
    ("Key rotation and atomic workload credential lifecycle",
     (SOURCE + "jwks.py", SOURCE + "workload_credentials.py", SOURCE + "migrations/015_workload_credential_lifecycle.sql",
      UI + "WorkloadCredentials.tsx", TEST + "test_signing_keys.py", TEST + "test_workload_credentials.py"),
     ("/v1/agents/{agent_id}/credentials", "/v1/agents/{agent_id}/credentials/{credential_id}/rotate"),
     ("test_refresh_rotates_keys_and_closes_after_cache_expiry",
      "test_signed_organization_cannot_be_replaced_by_header",
      "test_scoped_credential_rotation_and_disable_are_revocable")),
    ("Seat controls, metered invoices and synthetic payments",
     (SOURCE + "billing.py", SOURCE + "commercial.py", SOURCE + "migrations/016_commercial_invoices.sql",
      UI + "Billing.tsx", TEST + "test_commercial_billing.py"),
     ("/v1/billing/usage/{month}", "/v1/billing/invoices/{month}", "/v1/billing/invoices/{month}/test-payment"),
     ("test_closed_month_invoices_and_test_payment_are_tenant_scoped_and_idempotent",
      "test_test_billing_fails_closed_without_preview",
      "test_seat_limit_spans_normal_members_and_scim_provisioning", "test_seat_limit_serializes_restricted_database_writers")),
    ("Inbound A2A task interoperability and durable cancellation",
     (SOURCE + "a2a_inbound.py", SOURCE + "migrations/017_a2a_tasks.sql", TEST + "test_a2a_inbound.py"),
     ("/.well-known/agent-card.json", "/v1/a2a"),
     ("test_official_a2a_sdk_scoped_runtime_deduplication_and_cancellation",
      "test_blocking_a2a_send_returns_native_result_or_recoverable_deadline")),
    ("Fixed-ABI local WebAssembly execution",
     (SOURCE + "isolation.py", SOURCE + "_windows_isolation.py", TEST + "test_isolation.py"),
     ("/v1/runtime/capabilities",),
     ("test_real_compute_uses_fresh_sandbox_state", "test_unavailable_ambient_capabilities",
      "test_hosted_lifecycle_stays_disabled_without_reviewed_dependency", "test_memory_cap_and_bounds",
      "test_parent_kills_timed_out_process_and_cleans_directory")),
    ("Governed counter workflow effects and recovery",
     (SOURCE + "runtime/store.py", SOURCE + "runtime/workflows.py", SOURCE + "runtime/worker.py",
      SOURCE + "actions.py", SOURCE + "migrations/023_workflow_counter_actions.sql", SOURCE + "sdk.py",
      UI + "WorkflowAdministration.tsx", TEST + "test_workflow_counter.py"),
     ("/v1/runtime/workflow-runs", "/v1/runtime/workflow-runs/{run_id}", "/v1/actions/{action_id}/receipt"),
     ("test_governed_counter_workflow_recovers_committed_effect_after_process_death",
      "test_workflow_rechecks_the_bound_credential_and_vote_after_claim",
      "test_counter_conflict_is_verified_without_reapplying", "test_expired_counter_claim_cannot_apply_or_settle")),
    ("Multiple project and exact environment grants",
     (SOURCE + "scopes.py", SOURCE + "auth.py", SOURCE + "scim_storage.py",
      SOURCE + "migrations/020_multiple_resource_scopes.sql", UI + "ResourceScopeAdministration.tsx",
      TEST + "test_multi_project_access.py"),
     ("/v1/members/{principal_id}/resource-scopes", "/v1/members/{principal_id}/resource-scope", "/v1/agents"),
     ("test_union_keeps_exact_environment_pairs_and_revalidates_live_approval",
      "test_scim_pause_preserves_grants_but_reactivation_requires_a_new_session")),
    ("A2A streaming send and durable task subscriptions",
     (SOURCE + "a2a_inbound.py", SOURCE + "migrations/021_a2a_stream_index.sql", TEST + "test_a2a_inbound.py"),
     ("/v1/a2a", "/.well-known/agent-card.json"),
     ("test_official_a2a_sdk_send_and_subscription_follow_durable_events_in_order",
      "test_stream_cutoff_live_revocation_and_exact_ownership")),
    ("Batched tenant transaction settings",
     (SOURCE + "db.py", TEST + "test_transaction_scope.py"), (),
     ("test_scope_is_local_to_a_pooled_transaction_and_savepoint", "test_statement_deadline_and_lock_timeout_remain_enforced")),
    ("Migration ledger startup and readiness gate",
     (SOURCE + "db.py", SOURCE + "app.py", SOURCE + "migrations/024_schema_readiness.sql", TEST + "test_schema_readiness.py"),
     ("/healthz", "/readyz"), ("test_api_requires_all_bundled_migrations_with_matching_checksums",)),
    ("Tenant-safe operational summaries",
     (SOURCE + "operations.py", SOURCE + "migrations/025_observability_summary.sql", TEST + "test_operational_summary.py"),
     ("/v1/observability/summary",), ("test_operational_summary_preserves_tenant_and_time_boundaries",)),
    ("Independently verified HTTP writes and workflow recovery",
     (SOURCE + "effects.py", SOURCE + "actions.py", SOURCE + "migrations/026_verified_effects.sql",
      SOURCE + "runtime/store.py", UI + "VerifiedConnectors.tsx", TEST + "test_external_effects.py"),
     ("/v1/effect-connectors", "/v1/actions/{action_id}/reconcile", "/v1/runtime/workflow-runs"),
     ("test_http_write_has_exact_approvals_pinned_contract_and_independent_receipt",
      "test_response_loss_and_partial_effect_use_independent_observation",
      "test_acceptance_without_authoritative_evidence_stays_uncertain",
      "test_connector_workflow_recovers_without_replaying_effect")),
    ("Tenant model budget reservation and outcome reconciliation",
     (SOURCE + "model_broker/store.py", SOURCE + "model_broker/providers.py", SOURCE + "migrations/027_model_broker.sql",
      UI + "ModelGovernance.tsx", TEST + "test_model_broker.py"),
     ("/v1/models/catalog", "/v1/models/budget", "/v1/models/requests/{request_id}/dispatch",
      "/v1/models/requests/{request_id}/reconcile"),
     ("test_provider_contract_actual_usage_and_tenant_privacy",
      "test_concurrent_reservations_and_dispatch_across_api_instances",
      "test_lost_process_after_provider_acceptance_retains_reservation",
      "test_pre_dispatch_and_inflight_cancellation_and_live_authority",
      "test_lowered_budget_blocks_dispatch_and_expired_reservation_releases")),
    ("MCP 2026-07-28 reviewed resource subscriptions",
     (SOURCE + "gateway/subscriptions.py", SOURCE + "gateway_binding.py", TEST + "test_gateway_subscriptions.py"), (),
     ("test_official_mcp_resource_subscriptions_use_live_policy_and_credential",
      "test_gateway_subscription_heartbeat_cutoff_and_client_close_release_slots")),
    ("Stripe sandbox signed refund and cancellation projections",
     (SOURCE + "stripe_sandbox.py", SOURCE + "migrations/029_stripe_sandbox.sql", UI + "Billing.tsx",
      TEST + "test_stripe_sandbox.py"),
     ("/v1/billing/stripe-sandbox/webhooks/{destination}", "/v1/billing/stripe-sandbox/invoices/{month}",
      "/v1/billing/stripe-sandbox/subscription"),
     ("test_signature_matches_official_sdk_for_exact_bytes_and_rotation",
      "test_stripe_refunds_converge_on_one_projection_across_two_api_replicas",
      "test_stripe_sandbox_cancellation_has_no_effect_on_actual_entitlements")),
    ("Independent HTTPS audit witness rotation and rollback detection",
     (SOURCE + "audit_witness_remote.py", SOURCE + "audit_retention.py", TEST + "test_remote_audit_witness.py"),
     ("/v1/audit/anchors", "/v1/audit/retention/sweep"),
     ("test_remote_witness_preserves_checkpoint_history_across_rotation_and_detects_rollback",
      "test_postgres_retention_uses_independent_rotated_receipts_and_rejects_revoked_boundaries")),
    ("Committed workflow wake signals with durable polling fallback",
     (SOURCE + "runtime/notifications.py", SOURCE + "runtime/worker.py", SOURCE + "migrations/031_workflow_wakeup.sql",
      TEST + "test_workflow_notifications.py"),
     ("/v1/runtime/jobs",), ("test_queue_notifications_are_delivered_only_after_commit_and_have_no_payload",)),
)


def git(*args: str) -> str:
    return subprocess.check_output(("git", *args), cwd=ROOT, encoding="utf-8").strip()


def load_report(path: Path):
    data = path.read_bytes()
    tree = ElementTree.fromstring(data)
    cases = []
    for case in tree.iter("testcase"):
        status = next((tag for tag in ("failure", "error", "skipped") if case.find(tag) is not None), "passed")
        cases.append((case.attrib["name"], status))
    summary = {status: sum(actual == status for _, actual in cases) for status in ("passed", "failure", "error", "skipped")}
    return {"name": path.name, "sha256": hashlib.sha256(data).hexdigest(), "cases": summary}, cases


def generate(commit: str, reports: list[Path], fixture_reports: list[Path]) -> dict:
    source = git("rev-parse", "--verify", f"{commit}^{{commit}}")
    tracked = {}
    for line in git("ls-tree", "-r", source).splitlines():
        prefix, filename = line.split("\t", 1)
        tracked[filename] = prefix.split()[-1]
    contract = json.loads(git("show", f"{source}:protocol/syndra-enterprise-v1.openapi.json"))["paths"]
    test_reports, cases = [], []
    for report in reports:
        summary, read = load_report(report)
        test_reports.append(summary)
        cases.extend(read)
    coverage = []
    for title, files, paths, tests in FEATURES:
        evidence = {
            expected: [[name, status] for name, status in cases if name == expected or name.startswith(expected + "[")]
            for expected in tests
        }
        artifacts = {name: tracked.get(name) for name in files}
        api = {path: sorted(contract.get(path, {})) for path in paths}
        passed = all(all(status == "passed" for _, status in matches) and matches for matches in evidence.values())
        state = "IMPLEMENTED_AND_TESTED" if passed and all(artifacts.values()) and all(api.values()) else "PARTIAL"
        coverage.append({"scope": title, "status": state, "git_blobs": artifacts, "openapi_paths": api, "tests": evidence})
    fixtures = {path.name: json.loads(path.read_text(encoding="utf-8-sig")) for path in fixture_reports}
    changed = git("diff", "--no-renames", "--name-only", "-z", COMPLETION_START, source)
    inventory = {path: tracked.get(path) for path in changed.split("\0") if path}
    return {
        "source_commit": source, "release_baseline": RELEASE_BASELINE, "previous_preview": PREVIEW_BASELINE,
        "completion_start": COMPLETION_START, "changes_since_completion_start": inventory,
        "diff_against_release": git("diff", "--shortstat", RELEASE_BASELINE, source),
        "diff_since_preview": git("diff", "--shortstat", PREVIEW_BASELINE, source),
        "test_reports": test_reports, "fixture_evidence": fixtures, "verified_scopes": coverage,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", default="HEAD")
    parser.add_argument("--junit", type=Path, action="append", required=True)
    parser.add_argument("--fixture-report", type=Path, action="append", default=[])
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = generate(args.commit, args.junit, args.fixture_report)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
