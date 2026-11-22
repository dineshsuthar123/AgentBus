"""Shared workflow transitions inside the durable runtime transaction."""

from ..audit import append_event
from .workflow_models import WORKFLOW_START_ROLES


def stop_ineligible_workflows(conn, tenant_id: str, worker_id: str) -> None:
    stopped = conn.execute(
        """
        WITH ineligible AS (
            SELECT r.id, CASE WHEN r.deadline_at <= statement_timestamp()
                             THEN 'deadline_exceeded' ELSE 'requester_revoked' END AS reason
            FROM runtime_workflow_runs r
            LEFT JOIN principals p ON p.tenant_id = r.tenant_id AND p.id = r.requester_id
            LEFT JOIN agents a ON a.tenant_id = r.tenant_id AND a.id = r.requester_agent_id
            LEFT JOIN principal_resource_scopes s ON s.tenant_id = p.tenant_id AND s.principal_id = p.id
            WHERE r.tenant_id = %s AND r.status = 'running' AND NOT r.cancel_requested
                AND (r.deadline_at <= statement_timestamp() OR p.enabled IS NOT TRUE
                     OR p.role <> ALL(%s) OR ((p.role = 'service_agent') <> (r.requester_agent_id IS NOT NULL))
                     OR (r.requester_agent_id IS NOT NULL AND a.enabled IS NOT TRUE)
                     OR s.principal_id IS NOT NULL)
            ORDER BY r.deadline_at, r.id LIMIT 32
        )
        UPDATE runtime_workflow_runs r SET cancel_requested = true, stop_reason = i.reason,
            paused = false, updated_at = clock_timestamp()
        FROM ineligible i WHERE r.tenant_id = %s AND r.id = i.id
        RETURNING r.id, r.stop_reason
        """,
        (tenant_id, list(WORKFLOW_START_ROLES), tenant_id),
    ).fetchall()
    for run in stopped:
        append_event(conn, tenant_id, worker_id, "runtime.workflow.stop_requested", run["id"],
                     {"reason": run["stop_reason"]})
        cancel_pending(conn, tenant_id, run["id"])
        settle_workflow(conn, tenant_id, run["id"], worker_id)


def cancel_pending(conn, tenant_id: str, run_id: str) -> None:
    conn.execute(
        """
        UPDATE runtime_jobs SET cancel_requested = true,
            status = CASE WHEN status = 'queued' THEN 'cancelled' ELSE status END,
            updated_at = clock_timestamp()
        WHERE tenant_id = %s AND workflow_run_id = %s AND status IN ('queued', 'running')
        """,
        (tenant_id, run_id),
    )


def settle_workflow(conn, tenant_id: str, run_id: str, actor_id: str) -> None:
    status = conn.execute(
        """
        SELECT CASE WHEN bool_or(status IN ('queued', 'running')) THEN 'running'
                    WHEN bool_or(status = 'uncertain') THEN 'uncertain'
                    WHEN bool_or(status = 'failed') THEN 'failed'
                    WHEN bool_or(status = 'cancelled') THEN 'cancelled'
                    ELSE 'succeeded' END AS status
        FROM runtime_jobs WHERE tenant_id = %s AND workflow_run_id = %s
        """,
        (tenant_id, run_id),
    ).fetchone()["status"]
    if status == "running":
        return
    updated = conn.execute(
        """
        UPDATE runtime_workflow_runs SET status = %s, paused = false, updated_at = clock_timestamp()
        WHERE tenant_id = %s AND id = %s AND status = 'running'
        """,
        (status, tenant_id, run_id),
    ).rowcount
    if updated:
        append_event(conn, tenant_id, actor_id, f"runtime.workflow.{status}", run_id, {})


def prerequisite_results(conn, tenant_id: str, job_id: str) -> dict:
    return {
        row["workflow_step"]: row["result"]
        for row in conn.execute(
            """
            SELECT parent.workflow_step, parent.result
            FROM runtime_workflow_dependencies d
            JOIN runtime_jobs parent ON parent.tenant_id = d.tenant_id AND parent.id = d.prerequisite_job_id
            WHERE d.tenant_id = %s AND d.job_id = %s AND parent.status = 'succeeded'
            """,
            (tenant_id, job_id),
        ).fetchall()
    }
