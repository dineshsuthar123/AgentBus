CREATE TABLE dispatch_budgets (
    tenant_id text NOT NULL REFERENCES organizations(id),
    id text NOT NULL,
    project text,
    environment text,
    operation text,
    monthly_limit integer NOT NULL CHECK (monthly_limit BETWEEN 1 AND 10000000),
    enabled boolean NOT NULL DEFAULT true,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id,id),
    UNIQUE NULLS NOT DISTINCT (tenant_id,project,environment,operation)
);
CREATE TABLE dispatch_budget_meter (
    tenant_id text NOT NULL,
    budget_id text NOT NULL,
    month date NOT NULL,
    used integer NOT NULL CHECK (used > 0),
    PRIMARY KEY (tenant_id,budget_id,month),
    FOREIGN KEY (tenant_id,budget_id) REFERENCES dispatch_budgets(tenant_id,id)
);
SELECT apply_tenant_rls('dispatch_budgets'::regclass);
SELECT apply_tenant_rls('dispatch_budget_meter'::regclass);
GRANT SELECT,INSERT ON dispatch_budgets,dispatch_budget_meter TO syndra_enterprise_service;
GRANT UPDATE (monthly_limit,enabled,updated_at) ON dispatch_budgets TO syndra_enterprise_service;
GRANT UPDATE (used) ON dispatch_budget_meter TO syndra_enterprise_service;
