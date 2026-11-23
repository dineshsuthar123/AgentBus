CREATE INDEX a2a_runtime_events_by_task
    ON audit_events (tenant_id, target_id, sequence)
    WHERE kind IN (
        'runtime.job.claimed', 'runtime.job.retry', 'runtime.job.succeeded',
        'runtime.job.failed', 'runtime.job.cancelled', 'runtime.job.uncertain'
    );
