CREATE TABLE runtime_workflow_definitions (
    tenant_id text NOT NULL REFERENCES organizations(id),
    id text NOT NULL,
    revision integer NOT NULL CHECK (revision > 0),
    name text NOT NULL,
    definition jsonb NOT NULL,
    fingerprint text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, id, revision)
);

CREATE TABLE runtime_workflow_runs (
    tenant_id text NOT NULL REFERENCES organizations(id),
    id text NOT NULL,
    definition_id text NOT NULL,
    revision integer NOT NULL,
    requester_id text NOT NULL,
    idempotency_key text NOT NULL,
    attempt_budget integer NOT NULL CHECK (attempt_budget BETWEEN 1 AND 160),
    status text NOT NULL DEFAULT 'running' CHECK (status IN
        ('running', 'succeeded', 'failed', 'cancelled', 'uncertain')),
    paused boolean NOT NULL DEFAULT false,
    cancel_requested boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, id),
    UNIQUE (tenant_id, requester_id, idempotency_key),
    FOREIGN KEY (tenant_id, definition_id, revision)
        REFERENCES runtime_workflow_definitions(tenant_id, id, revision)
);
CREATE INDEX runtime_workflow_run_history
    ON runtime_workflow_runs (tenant_id, created_at DESC, id DESC);

ALTER TABLE runtime_jobs
    DROP CONSTRAINT runtime_jobs_tenant_id_requester_id_idempotency_key_key,
    ADD COLUMN workflow_run_id text,
    ADD COLUMN workflow_step text,
    ADD COLUMN workflow_approval_role text,
    ADD COLUMN workflow_approval_hash text,
    ADD COLUMN worker_pool text NOT NULL DEFAULT 'default',
    ADD CONSTRAINT runtime_jobs_workflow_run_fk FOREIGN KEY (tenant_id, workflow_run_id)
        REFERENCES runtime_workflow_runs(tenant_id, id),
    ADD CONSTRAINT runtime_jobs_workflow_step_unique UNIQUE (tenant_id, workflow_run_id, workflow_step),
    ADD CONSTRAINT runtime_jobs_workflow_node_key UNIQUE (tenant_id, workflow_run_id, id),
    ADD CONSTRAINT runtime_jobs_workflow_step_binding CHECK ((workflow_run_id IS NULL) = (workflow_step IS NULL));
CREATE UNIQUE INDEX runtime_jobs_standalone_idempotency
    ON runtime_jobs (tenant_id, requester_id, idempotency_key) WHERE workflow_run_id IS NULL;
CREATE INDEX runtime_jobs_pool_queue ON runtime_jobs (tenant_id, worker_pool, priority DESC, available_at, id)
    WHERE status = 'queued';

CREATE TABLE runtime_workflow_dependencies (
    tenant_id text NOT NULL,
    run_id text NOT NULL,
    job_id text NOT NULL,
    prerequisite_job_id text NOT NULL,
    PRIMARY KEY (tenant_id, job_id, prerequisite_job_id),
    CHECK (job_id <> prerequisite_job_id),
    FOREIGN KEY (tenant_id, run_id, job_id) REFERENCES runtime_jobs(tenant_id, workflow_run_id, id),
    FOREIGN KEY (tenant_id, run_id, prerequisite_job_id) REFERENCES runtime_jobs(tenant_id, workflow_run_id, id)
);

CREATE TABLE runtime_workflow_approvals (
    tenant_id text NOT NULL,
    job_id text NOT NULL,
    approver_id text NOT NULL,
    fingerprint text NOT NULL,
    decision text NOT NULL CHECK (decision IN ('approve', 'reject')),
    decided_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, job_id, approver_id),
    FOREIGN KEY (tenant_id, job_id) REFERENCES runtime_jobs(tenant_id, id),
    FOREIGN KEY (tenant_id, approver_id) REFERENCES principals(tenant_id, id)
);

CREATE TABLE runtime_workers (
    tenant_id text NOT NULL REFERENCES organizations(id),
    id text NOT NULL,
    pool text NOT NULL,
    registered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    last_seen_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, id)
);
CREATE INDEX runtime_workers_recent ON runtime_workers (tenant_id, last_seen_at DESC, id);

SELECT apply_tenant_rls('runtime_workflow_definitions'::regclass);
SELECT apply_tenant_rls('runtime_workflow_runs'::regclass);
SELECT apply_tenant_rls('runtime_workflow_dependencies'::regclass);
SELECT apply_tenant_rls('runtime_workflow_approvals'::regclass);
SELECT apply_tenant_rls('runtime_workers'::regclass);
GRANT SELECT, INSERT ON runtime_workflow_definitions, runtime_workflow_dependencies, runtime_workflow_approvals
    TO syndra_enterprise_service;
GRANT SELECT, INSERT, UPDATE ON runtime_workflow_runs, runtime_workers TO syndra_enterprise_service;
