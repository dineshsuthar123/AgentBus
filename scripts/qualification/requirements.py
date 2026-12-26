"""Versioned, operation-specific acceptance. Discovery never certifies an operation."""

from __future__ import annotations

from hashlib import sha256

ASSERTIONS = {
    "invoke": "Invoke this interface on its declared fixture. Compare the result and target state to the procedure's independent oracle.",
    "deny": "Withhold the required authority or scope. Confirm denial and unchanged target state, including after replay.",
    "approval": "Change the exact arguments or revision after review. Confirm rejection without dispatch. Verify the original decision in the audit history.",
    "receipt": "Lose the response at commit. Resolve the original identity after restart. Verify exactly one retained effect and matching receipt.",
    "restore": "Restore a quarantined snapshot. Deny dispatch until inventory review. Reject stale credentials and stale attempts after activation.",
    "cancel": "Race cancellation with a possible commit. Observe acknowledgment, termination and independently reconciled effects separately.",
    "revoke": "Revoke an active identity. Deny subsequent dispatch using the old identity and confirm isolation of the other tenant.",
    "fence": "Resume a superseded worker. Verify denial of stale dispatch and advancement with the original operation identity.",
}

# Exact interfaces, not a search over test names or route substrings.
EXTRA = {
    "approval": {
        "syndra approve",
        "syndra reject",
        "syndra repair connected-approve",
        "shell approve",
        "shell reject",
        "shell org-approve",
        "shell org-reject",
        "POST /api/v1/runs/{run_id}/approvals/{approval_id}/approve",
        "POST /api/v1/runs/{run_id}/approvals/{approval_id}/reject",
        "POST /api/v1/customer-repair/plans/{plan_id}/approve",
        "POST /v1/actions/{action_id}/approvals",
        "POST /v1/runtime/workflow-runs/{run_id}/steps/{step_id}/approval",
    },
    "receipt": {
        "shell attach",
        "shell send",
        "shell resolve",
        "shell reconnect",
        "syndra run",
        "POST /api/v1/runs",
        "POST /api/v1/run-requests/resolve",
        "syndra repair connected-reconcile",
        "syndra repair connected-execute",
        "POST /api/v1/customer-repair/plans/{plan_id}/reconcile",
        "POST /api/v1/customer-repair/plans/{plan_id}/execute",
        "POST /v1/actions/{action_id}/execute",
        "POST /v1/actions/{action_id}/reconcile",
        "POST /v1/actions/{action_id}/dispatch",
        "POST /v1/models/requests/{request_id}/reconcile",
        "POST /v1/models/requests/{request_id}/dispatch",
    },
    "restore": {
        "syndra migrate apply",
        "syndra resume",
        "syndra daemon restart",
        "shell resume",
        "shell reconnect",
        "POST /api/v1/runs/{run_id}/resume",
        "python -m agentbus.enterprise migrate",
        "POST /v1/policies/{version}/restore",
    },
    "cancel": {
        "shell cancel",
        "shell index-cancel",
        "syndra repair connected-stop",
        "POST /api/v1/runs/{run_id}/cancel",
        "POST /api/v1/runs/{run_id}/tool-invocations/{invocation_id}/cancel",
        "POST /api/v1/customer-repair/plans/{plan_id}/stop",
        "POST /api/v1/replays/{replay_id}/cancel",
        "POST /api/v1/workspaces/{workspace_id}/index/cancel",
        "POST /v1/actions/{action_id}/cancel",
        "POST /v1/runtime/jobs/{job_id}/cancel",
        "POST /v1/models/requests/{request_id}/cancel",
    },
    "revoke": {
        "shell revoke-attach",
        "shell attach",
        "DELETE /v1/members/{member_id}",
        "PATCH /v1/members/{member_id}/role",
        "DELETE /v1/agents/{agent_id}/credentials/{credential_id}",
        "POST /v1/agents/{agent_id}/credentials/{credential_id}/rotate",
        "POST /v1/directory/credentials/{credential_id}/revoke",
        "PUT /v1/security/lockdown",
        "shell org-freeze",
        "shell org-unfreeze",
    },
    "fence": {
        "POST /v1/runtime/jobs",
        "POST /v1/runtime/workflow-runs",
        "POST /v1/runtime/workflow-runs/{run_id}/control/{command}",
    },
}


def operation(
    interface: str, profiles: tuple[str, ...], permission: str, risk: str | None
) -> dict:
    namespace = "enterprise" if "self-hosted" in profiles else "native"
    identifier = sha256(f"{namespace}\0{interface}".encode()).hexdigest()[:24]
    op = f"{namespace}-{identifier}"
    checks = ["invoke"]
    if (
        interface.partition(" ")[0] in {"POST", "PUT", "PATCH", "DELETE", "python"}
        or permission in {"Scoped provisioning credential", "Database operator"}
        or risk in {"write", "external"}
        or interface in {"Local Studio", "VS Code"}
        or any(interface in names for names in EXTRA.values())
        or interface
        in {
            "syndra config set",
            "syndra config unset",
            "syndra repair apply",
            "syndra trace import",
            "syndra trace gc",
            "syndra worktrees cleanup",
            "syndra cleanup",
            "syndra repair connected-purge-evidence",
        }
    ) and interface != "python -m agentbus.enterprise export-openapi":
        checks.append("deny")
    checks.extend(kind for kind, names in EXTRA.items() if interface in names)
    return {
        "operation_id": op,
        "requirements": {f"{op}.{kind}.v1": kind for kind in checks},
        "acceptance": {
            profile: {"state": "NOT_RUN", "executed_cases": {}} for profile in profiles
        },
    }
