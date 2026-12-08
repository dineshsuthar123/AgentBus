CREATE TABLE runtime_settings (
    tenant_id text PRIMARY KEY REFERENCES organizations(id),
    paused boolean NOT NULL DEFAULT false,
    max_queued integer NOT NULL DEFAULT 100 CHECK (max_queued BETWEEN 1 AND 1000),
    max_running integer NOT NULL DEFAULT 2 CHECK (max_running BETWEEN 1 AND 32)
);

CREATE TABLE runtime_jobs (
    tenant_id text NOT NULL REFERENCES organizations(id),
    id text NOT NULL,
    requester_id text NOT NULL,
    kind text NOT NULL,
    payload text NOT NULL,
    input_hash text NOT NULL,
    idempotency_key text NOT NULL,
    status text NOT NULL DEFAULT 'queued' CHECK (status IN
        ('queued', 'running', 'succeeded', 'failed', 'cancelled', 'uncertain')),
    priority integer NOT NULL CHECK (priority BETWEEN -100 AND 100),
    max_attempts integer NOT NULL CHECK (max_attempts BETWEEN 1 AND 5),
    attempt integer NOT NULL DEFAULT 0 CHECK (attempt >= 0),
    fence bigint NOT NULL DEFAULT 0 CHECK (fence >= 0),
    worker_id text,
    heartbeat_at timestamptz,
    lease_expires_at timestamptz,
    effect_started boolean NOT NULL DEFAULT false,
    cancel_requested boolean NOT NULL DEFAULT false,
    result jsonb,
    error_code text,
    available_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, id),
    UNIQUE (tenant_id, requester_id, idempotency_key),
    CHECK (
        (status = 'running' AND worker_id IS NOT NULL AND lease_expires_at IS NOT NULL)
        OR (status <> 'running' AND worker_id IS NULL AND lease_expires_at IS NULL)
    )
);

CREATE INDEX runtime_jobs_queue
    ON runtime_jobs (tenant_id, priority DESC, available_at, id)
    WHERE status = 'queued';
CREATE INDEX runtime_jobs_active
    ON runtime_jobs (tenant_id, lease_expires_at)
    WHERE status = 'running';
CREATE INDEX runtime_jobs_history ON runtime_jobs (tenant_id, created_at DESC, id DESC);

CREATE TABLE runtime_attempts (
    tenant_id text NOT NULL,
    job_id text NOT NULL,
    attempt integer NOT NULL,
    fence bigint NOT NULL,
    worker_id text NOT NULL,
    status text NOT NULL CHECK (status IN ('succeeded', 'failed', 'cancelled', 'uncertain', 'retry')),
    effect_started boolean NOT NULL,
    error_code text,
    finished_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, job_id, attempt),
    FOREIGN KEY (tenant_id, job_id) REFERENCES runtime_jobs(tenant_id, id)
);

SELECT apply_tenant_rls('runtime_settings'::regclass);
SELECT apply_tenant_rls('runtime_jobs'::regclass);
SELECT apply_tenant_rls('runtime_attempts'::regclass);
GRANT SELECT, INSERT, UPDATE ON runtime_settings, runtime_jobs TO syndra_enterprise_service;
GRANT SELECT, INSERT ON runtime_attempts TO syndra_enterprise_service;
