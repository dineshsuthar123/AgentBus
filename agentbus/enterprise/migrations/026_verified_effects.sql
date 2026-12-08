ALTER TABLE action_reconciliation_outbox
    DROP CONSTRAINT action_reconciliation_outbox_channel_check,
    ADD CHECK (channel IN ('counter', 'mcp', 'observer', 'external', 'verified_effect')),
    ADD COLUMN verification_fence bigint NOT NULL DEFAULT 0 CHECK (verification_fence >= 0),
    ADD COLUMN verification_lease_until timestamptz,
    ADD COLUMN verification_dispatched_at timestamptz,
    ADD CHECK (
        (channel = 'verified_effect' AND verification_fence > 0)
        OR (verification_fence = 0 AND verification_lease_until IS NULL AND verification_dispatched_at IS NULL)
    );

GRANT UPDATE (available_at, verification_fence, verification_lease_until, verification_dispatched_at)
    ON action_reconciliation_outbox TO syndra_enterprise_service;

CREATE TABLE verified_effect_intents (
    tenant_id text NOT NULL,
    action_id text NOT NULL,
    connector_id text NOT NULL,
    connector_revision text NOT NULL,
    connector_digest text NOT NULL CHECK (connector_digest ~ '^[0-9a-f]{64}$'),
    approval_fingerprint text NOT NULL CHECK (approval_fingerprint ~ '^[0-9a-f]{64}$'),
    operation_id text NOT NULL CHECK (operation_id ~ '^[0-9a-f]{32}$'),
    workflow_job_id text,
    deadline_at timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, action_id),
    UNIQUE (tenant_id, operation_id),
    FOREIGN KEY (tenant_id, action_id) REFERENCES action_reconciliation_outbox (tenant_id, action_id),
    FOREIGN KEY (tenant_id, workflow_job_id) REFERENCES runtime_jobs (tenant_id, id)
);
SELECT apply_tenant_rls('verified_effect_intents'::regclass);
GRANT SELECT, INSERT ON verified_effect_intents TO syndra_enterprise_service;

CREATE TABLE runtime_verified_effect_actions (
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
    FOREIGN KEY (tenant_id, job_id) REFERENCES runtime_jobs (tenant_id, id),
    FOREIGN KEY (tenant_id, action_id) REFERENCES actions (tenant_id, id),
    CHECK (
        (credential_id IS NOT NULL AND issuer IS NULL AND subject IS NULL AND identity_expires_at IS NULL)
        OR (credential_id IS NULL AND issuer IS NOT NULL AND subject IS NOT NULL AND identity_expires_at IS NOT NULL)
    )
);
SELECT apply_tenant_rls('runtime_verified_effect_actions'::regclass);
GRANT SELECT, INSERT ON runtime_verified_effect_actions TO syndra_enterprise_service;
