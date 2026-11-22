CREATE TABLE a2a_runtime_tasks (
    tenant_id text NOT NULL,
    job_id text NOT NULL,
    principal_id text NOT NULL,
    message_key text NOT NULL CHECK (message_key ~ '^[0-9a-f]{64}$'),
    context_id text NOT NULL CHECK (context_id ~ '^[0-9a-f]{32}$'),
    PRIMARY KEY (tenant_id, job_id),
    UNIQUE (tenant_id, principal_id, message_key),
    UNIQUE (tenant_id, context_id),
    FOREIGN KEY (tenant_id, job_id) REFERENCES runtime_jobs(tenant_id, id),
    FOREIGN KEY (tenant_id, principal_id) REFERENCES principals(tenant_id, id)
);
SELECT apply_tenant_rls('a2a_runtime_tasks'::regclass);
GRANT SELECT, INSERT ON a2a_runtime_tasks TO syndra_enterprise_service;
