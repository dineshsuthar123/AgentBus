CREATE TABLE model_budgets (
    tenant_id text PRIMARY KEY REFERENCES organizations(id),
    revision bigint NOT NULL CHECK (revision > 0),
    monthly_tokens bigint NOT NULL CHECK (monthly_tokens BETWEEN 1 AND 1000000000000),
    monthly_nano_usd bigint NOT NULL CHECK (monthly_nano_usd BETWEEN 0 AND 9000000000000000)
);
SELECT apply_tenant_rls('model_budgets'::regclass);
GRANT SELECT, INSERT, UPDATE (revision, monthly_tokens, monthly_nano_usd)
    ON model_budgets TO syndra_enterprise_service;

CREATE TABLE model_budget_usage (
    tenant_id text NOT NULL REFERENCES model_budgets(tenant_id),
    month date NOT NULL,
    held_tokens bigint NOT NULL DEFAULT 0 CHECK (held_tokens >= 0),
    held_nano_usd bigint NOT NULL DEFAULT 0 CHECK (held_nano_usd >= 0),
    used_tokens bigint NOT NULL DEFAULT 0 CHECK (used_tokens >= 0),
    used_nano_usd bigint NOT NULL DEFAULT 0 CHECK (used_nano_usd >= 0),
    PRIMARY KEY (tenant_id, month)
);
SELECT apply_tenant_rls('model_budget_usage'::regclass);
GRANT SELECT, INSERT, UPDATE (held_tokens, held_nano_usd, used_tokens, used_nano_usd)
    ON model_budget_usage TO syndra_enterprise_service;

CREATE TABLE model_policy_versions (
    tenant_id text NOT NULL REFERENCES organizations(id),
    model_id text NOT NULL,
    revision bigint NOT NULL CHECK (revision > 0),
    enabled boolean NOT NULL,
    binding_digest text NOT NULL CHECK (binding_digest ~ '^[0-9a-f]{64}$'),
    max_input_tokens integer NOT NULL CHECK (max_input_tokens BETWEEN 64 AND 65536),
    max_output_tokens integer NOT NULL CHECK (max_output_tokens BETWEEN 1 AND 16384),
    input_nano_usd integer NOT NULL CHECK (input_nano_usd BETWEEN 0 AND 10000000),
    output_nano_usd integer NOT NULL CHECK (output_nano_usd BETWEEN 0 AND 10000000),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, model_id, revision)
);
SELECT apply_tenant_rls('model_policy_versions'::regclass);
GRANT SELECT, INSERT ON model_policy_versions TO syndra_enterprise_service;

CREATE TABLE model_requests (
    tenant_id text NOT NULL,
    id text NOT NULL,
    agent_id text NOT NULL,
    principal_id text NOT NULL,
    project text NOT NULL,
    environment text NOT NULL,
    model_id text NOT NULL,
    provider text NOT NULL CHECK (provider IN ('openai_compatible','azure_openai','ollama')),
    price_revision bigint NOT NULL,
    request_digest text NOT NULL CHECK (request_digest ~ '^[0-9a-f]{64}$'),
    idempotency_key text NOT NULL,
    month date NOT NULL,
    input_token_ceiling integer NOT NULL CHECK (input_token_ceiling BETWEEN 64 AND 65536),
    output_token_ceiling integer NOT NULL CHECK (output_token_ceiling BETWEEN 1 AND 16384),
    reserved_nano_usd bigint NOT NULL CHECK (reserved_nano_usd >= 0),
    state text NOT NULL CHECK (state IN ('reserved','dispatched','uncertain','settled','cancelled','expired')),
    cancel_requested boolean NOT NULL DEFAULT false,
    expires_at timestamptz NOT NULL,
    dispatch_deadline timestamptz,
    dispatch_policy_version bigint,
    input_tokens integer CHECK (input_tokens BETWEEN 0 AND 1000000),
    output_tokens integer CHECK (output_tokens BETWEEN 0 AND 1000000),
    actual_nano_usd bigint CHECK (actual_nano_usd >= 0),
    usage_source text CHECK (usage_source IN ('provider_reported','operator_attested')),
    output_digest text CHECK (output_digest ~ '^[0-9a-f]{64}$'),
    provider_status integer CHECK (provider_status BETWEEN 100 AND 599),
    outcome_code text,
    evidence_digest text CHECK (evidence_digest ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, id),
    UNIQUE (tenant_id, principal_id, agent_id, idempotency_key),
    FOREIGN KEY (tenant_id, agent_id) REFERENCES agents(tenant_id,id),
    FOREIGN KEY (tenant_id, principal_id) REFERENCES principals(tenant_id,id),
    FOREIGN KEY (tenant_id, model_id, price_revision) REFERENCES model_policy_versions(tenant_id,model_id,revision),
    FOREIGN KEY (tenant_id, month) REFERENCES model_budget_usage(tenant_id,month),
    CHECK (
        (state = 'settled' AND input_tokens IS NOT NULL AND output_tokens IS NOT NULL
            AND actual_nano_usd IS NOT NULL AND usage_source IS NOT NULL)
        OR (state <> 'settled' AND input_tokens IS NULL AND output_tokens IS NULL
            AND actual_nano_usd IS NULL AND usage_source IS NULL)
    ),
    CHECK ((dispatch_deadline IS NULL) = (dispatch_policy_version IS NULL)),
    CHECK ((state IN ('dispatched','uncertain','settled')) = (dispatch_deadline IS NOT NULL))
);
SELECT apply_tenant_rls('model_requests'::regclass);
GRANT SELECT, INSERT, UPDATE (state, cancel_requested, dispatch_deadline, dispatch_policy_version,
    input_tokens, output_tokens, actual_nano_usd, usage_source, output_digest, provider_status,
    outcome_code, evidence_digest, updated_at) ON model_requests TO syndra_enterprise_service;

CREATE INDEX model_requests_expirable ON model_requests (tenant_id, expires_at) WHERE state = 'reserved';
CREATE INDEX model_requests_dispatch_stale ON model_requests (tenant_id, dispatch_deadline) WHERE state = 'dispatched';
CREATE INDEX model_requests_audit_page ON model_requests (tenant_id, state, created_at DESC, id DESC);
CREATE INDEX model_requests_agent_page ON model_requests (tenant_id, principal_id, agent_id, created_at DESC, id DESC);
CREATE INDEX model_requests_provider_outcomes ON model_requests (tenant_id, model_id, created_at DESC, id DESC)
    WHERE state IN ('uncertain','settled') AND outcome_code IS NOT NULL;
CREATE INDEX model_requests_provider_guard ON model_requests (tenant_id, model_id, price_revision)
    WHERE outcome_code = 'provider_limits_exceeded';
