CREATE INDEX actions_observability_window
    ON actions (tenant_id, created_at) INCLUDE (decision, state, verification_state);

CREATE INDEX runtime_jobs_status_counts
    ON runtime_jobs (tenant_id, status);
