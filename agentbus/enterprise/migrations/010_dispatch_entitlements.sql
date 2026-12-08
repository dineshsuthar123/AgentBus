CREATE TABLE enterprise_subscriptions (
    tenant_id text PRIMARY KEY REFERENCES organizations(id),
    plan text NOT NULL CHECK (plan IN ('evaluation', 'business')),
    state text NOT NULL CHECK (state IN ('trial', 'active', 'suspended', 'cancelled')),
    expires_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (state <> 'trial' OR expires_at IS NOT NULL)
);
SELECT apply_tenant_rls('enterprise_subscriptions'::regclass);
GRANT SELECT ON enterprise_subscriptions TO syndra_enterprise_service;

CREATE TABLE enterprise_dispatch_meter (
    tenant_id text NOT NULL REFERENCES organizations(id),
    month date NOT NULL,
    dispatched bigint NOT NULL CHECK (dispatched > 0),
    PRIMARY KEY (tenant_id,month)
);
INSERT INTO enterprise_dispatch_meter (tenant_id,month,dispatched)
SELECT tenant_id,date_trunc('month',dispatched_at AT TIME ZONE 'UTC')::date,count(*)
FROM actions WHERE dispatched_at IS NOT NULL GROUP BY 1,2;
SELECT apply_tenant_rls('enterprise_dispatch_meter'::regclass);
GRANT SELECT,INSERT ON enterprise_dispatch_meter TO syndra_enterprise_service;
GRANT UPDATE (dispatched) ON enterprise_dispatch_meter TO syndra_enterprise_service;
