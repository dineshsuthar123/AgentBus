DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'syndra_enterprise_service') THEN
        CREATE ROLE syndra_enterprise_service NOLOGIN;
    END IF;
END;
$$;

REVOKE ALL ON SCHEMA syndra_enterprise FROM PUBLIC;
GRANT USAGE ON SCHEMA syndra_enterprise TO syndra_enterprise_service;

-- DDL helper for versioned migrations. Only the migration owner may execute it.
CREATE FUNCTION apply_tenant_rls(relation regclass) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    EXECUTE format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY', relation);
    EXECUTE format('ALTER TABLE %s FORCE ROW LEVEL SECURITY', relation);
    EXECUTE format(
        'CREATE POLICY tenant_scope ON %s USING (tenant_id = nullif(current_setting(''syndra.tenant_id'', true), '''')) WITH CHECK (tenant_id = nullif(current_setting(''syndra.tenant_id'', true), ''''))',
        relation
    );
END;
$$;
REVOKE ALL ON FUNCTION apply_tenant_rls(regclass) FROM PUBLIC;

CREATE TABLE organizations (
    id text PRIMARY KEY,
    name text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    enabled boolean NOT NULL DEFAULT true,
    monthly_action_limit integer NOT NULL DEFAULT 10000 CHECK (monthly_action_limit > 0),
    audit_sequence bigint NOT NULL DEFAULT 0,
    audit_digest text NOT NULL DEFAULT ''
);
ALTER TABLE organizations ENABLE ROW LEVEL SECURITY;
ALTER TABLE organizations FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_scope ON organizations
    USING (id = nullif(current_setting('syndra.tenant_id', true), ''))
    WITH CHECK (id = nullif(current_setting('syndra.tenant_id', true), ''));

CREATE TABLE principals (
    tenant_id text NOT NULL REFERENCES organizations(id),
    id text NOT NULL,
    role text NOT NULL CHECK (role IN ('owner','admin','security_admin','policy_admin','developer','operator','approver','auditor','viewer','service_agent')),
    enabled boolean NOT NULL DEFAULT true,
    issuer text,
    subject text,
    scim_user_name text,
    scim_external_id text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, id),
    UNIQUE (tenant_id, issuer, subject),
    UNIQUE (tenant_id, scim_user_name),
    UNIQUE (tenant_id, scim_external_id),
    CHECK ((issuer IS NULL) = (subject IS NULL))
);

CREATE TABLE agents (
    tenant_id text NOT NULL REFERENCES organizations(id),
    id text NOT NULL,
    name text NOT NULL,
    project text NOT NULL,
    environment text NOT NULL,
    framework text NOT NULL,
    provider text NOT NULL,
    owner_id text NOT NULL,
    capabilities jsonb NOT NULL,
    version text NOT NULL,
    enabled boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    last_seen_at timestamptz,
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, owner_id) REFERENCES principals(tenant_id, id)
);
CREATE INDEX agents_list ON agents (tenant_id, id);

CREATE TABLE agent_revisions (
    tenant_id text NOT NULL,
    agent_id text NOT NULL,
    revision bigint GENERATED ALWAYS AS IDENTITY,
    snapshot jsonb NOT NULL,
    actor_id text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, agent_id, revision),
    FOREIGN KEY (tenant_id, agent_id) REFERENCES agents(tenant_id, id)
);

CREATE TABLE credentials (
    tenant_id text NOT NULL,
    id text NOT NULL,
    principal_id text NOT NULL,
    agent_id text,
    token_digest text NOT NULL,
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id,id),
    UNIQUE (tenant_id,token_digest),
    FOREIGN KEY (tenant_id,principal_id) REFERENCES principals(tenant_id,id),
    FOREIGN KEY (tenant_id,agent_id) REFERENCES agents(tenant_id,id)
);

CREATE TABLE oidc_workloads (
    tenant_id text NOT NULL,
    principal_id text NOT NULL,
    agent_id text NOT NULL,
    PRIMARY KEY (tenant_id,principal_id),
    FOREIGN KEY (tenant_id,principal_id) REFERENCES principals(tenant_id,id),
    FOREIGN KEY (tenant_id,agent_id) REFERENCES agents(tenant_id,id)
);

CREATE TABLE policy_versions (
    tenant_id text NOT NULL REFERENCES organizations(id),
    version integer NOT NULL CHECK (version > 0),
    rules jsonb NOT NULL,
    author_id text NOT NULL,
    published_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id,version),
    FOREIGN KEY (tenant_id,author_id) REFERENCES principals(tenant_id,id)
);

CREATE TABLE actions (
    tenant_id text NOT NULL,
    id text NOT NULL,
    agent_id text NOT NULL,
    initiator_id text NOT NULL,
    operation text NOT NULL,
    resource text NOT NULL,
    arguments jsonb NOT NULL,
    idempotency_key text NOT NULL,
    request_digest text NOT NULL,
    fingerprint text NOT NULL,
    policy_version integer NOT NULL,
    decision text NOT NULL,
    decision_details jsonb NOT NULL,
    approval_expires_at timestamptz,
    state text NOT NULL,
    verification_state text,
    reported_result jsonb,
    observation jsonb,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    dispatched_at timestamptz,
    finished_at timestamptz,
    PRIMARY KEY (tenant_id,id),
    UNIQUE (tenant_id,initiator_id,idempotency_key),
    FOREIGN KEY (tenant_id,agent_id) REFERENCES agents(tenant_id,id),
    FOREIGN KEY (tenant_id,initiator_id) REFERENCES principals(tenant_id,id)
);
CREATE INDEX actions_list ON actions (tenant_id, created_at DESC, id DESC);
CREATE INDEX action_denials ON actions (tenant_id, agent_id, created_at DESC) WHERE decision = 'DENY';

CREATE TABLE approvals (
    tenant_id text NOT NULL,
    action_id text NOT NULL,
    actor_id text NOT NULL,
    actor_role text NOT NULL,
    stage integer NOT NULL,
    decision text NOT NULL,
    reason text,
    fingerprint text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id,action_id,actor_id),
    FOREIGN KEY (tenant_id,action_id) REFERENCES actions(tenant_id,id),
    FOREIGN KEY (tenant_id,actor_id) REFERENCES principals(tenant_id,id)
);

CREATE TABLE audit_events (
    tenant_id text NOT NULL REFERENCES organizations(id),
    sequence bigint NOT NULL,
    actor_id text NOT NULL,
    kind text NOT NULL,
    target_id text NOT NULL,
    details jsonb NOT NULL,
    created_at timestamptz NOT NULL,
    digest text NOT NULL,
    previous_digest text NOT NULL,
    PRIMARY KEY (tenant_id,sequence)
);

CREATE TABLE verification_counters (
    tenant_id text NOT NULL REFERENCES organizations(id),
    resource text NOT NULL,
    value bigint NOT NULL,
    revision bigint NOT NULL,
    last_action_id text,
    PRIMARY KEY (tenant_id,resource),
    FOREIGN KEY (tenant_id,last_action_id) REFERENCES actions(tenant_id,id)
);

CREATE TABLE monthly_usage (
    tenant_id text NOT NULL REFERENCES organizations(id),
    month date NOT NULL,
    actions integer NOT NULL CHECK (actions >= 0),
    PRIMARY KEY (tenant_id,month)
);

CREATE TABLE security_alerts (
    tenant_id text NOT NULL,
    id text NOT NULL,
    agent_id text NOT NULL,
    action_id text NOT NULL,
    severity text NOT NULL,
    rule text NOT NULL,
    state text NOT NULL DEFAULT 'OPEN',
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    acknowledged_at timestamptz,
    PRIMARY KEY (tenant_id,id),
    UNIQUE (tenant_id,action_id,rule),
    FOREIGN KEY (tenant_id,action_id) REFERENCES actions(tenant_id,id),
    FOREIGN KEY (tenant_id,agent_id) REFERENCES agents(tenant_id,id)
);
CREATE INDEX security_alerts_list ON security_alerts (tenant_id,created_at DESC,id DESC);

SELECT apply_tenant_rls('principals'::regclass);
SELECT apply_tenant_rls('agents'::regclass);
SELECT apply_tenant_rls('agent_revisions'::regclass);
SELECT apply_tenant_rls('credentials'::regclass);
SELECT apply_tenant_rls('oidc_workloads'::regclass);
SELECT apply_tenant_rls('policy_versions'::regclass);
SELECT apply_tenant_rls('actions'::regclass);
SELECT apply_tenant_rls('approvals'::regclass);
SELECT apply_tenant_rls('audit_events'::regclass);
SELECT apply_tenant_rls('verification_counters'::regclass);
SELECT apply_tenant_rls('monthly_usage'::regclass);
SELECT apply_tenant_rls('security_alerts'::regclass);

GRANT SELECT ON organizations TO syndra_enterprise_service;
GRANT UPDATE (audit_sequence,audit_digest,monthly_action_limit,enabled) ON organizations TO syndra_enterprise_service;
GRANT SELECT,INSERT,UPDATE ON principals,agents,credentials,actions,verification_counters,monthly_usage,security_alerts TO syndra_enterprise_service;
GRANT SELECT,INSERT,DELETE ON oidc_workloads TO syndra_enterprise_service;
GRANT SELECT,INSERT ON agent_revisions,policy_versions,approvals,audit_events TO syndra_enterprise_service;
GRANT USAGE ON SEQUENCE agent_revisions_revision_seq TO syndra_enterprise_service;
