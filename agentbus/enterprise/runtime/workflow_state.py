"""Shared workflow transitions inside the durable runtime transaction."""

from ..audit import append_event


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
