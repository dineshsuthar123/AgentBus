CREATE TABLE runtime_counter_actions (
    tenant_id text NOT NULL,
    job_id text NOT NULL,
    action_id text NOT NULL,
    fingerprint text NOT NULL CHECK (fingerprint ~ '^[0-9a-f]{64}$'),
    credential_id text,
    issuer text,
    subject text,
    identity_expires_at bigint,
    PRIMARY KEY (tenant_id, job_id),
    UNIQUE (tenant_id, action_id),
    FOREIGN KEY (tenant_id, job_id) REFERENCES runtime_jobs(tenant_id, id),
    FOREIGN KEY (tenant_id, action_id) REFERENCES actions(tenant_id, id),
    CHECK (
        (credential_id IS NOT NULL AND issuer IS NULL AND subject IS NULL AND identity_expires_at IS NULL)
        OR (credential_id IS NULL AND issuer IS NOT NULL AND subject IS NOT NULL AND identity_expires_at IS NOT NULL)
    )
);
SELECT apply_tenant_rls('runtime_counter_actions'::regclass);
GRANT SELECT, INSERT ON runtime_counter_actions TO syndra_enterprise_service;
