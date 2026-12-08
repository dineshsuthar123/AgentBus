CREATE TABLE principal_resource_scopes (
    tenant_id text NOT NULL,
    principal_id text NOT NULL,
    project text NOT NULL,
    environment text,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id,principal_id),
    FOREIGN KEY (tenant_id,principal_id) REFERENCES principals(tenant_id,id)
);
SELECT apply_tenant_rls('principal_resource_scopes'::regclass);
GRANT SELECT,INSERT,DELETE ON principal_resource_scopes TO syndra_enterprise_service;
GRANT UPDATE (project,environment,updated_at) ON principal_resource_scopes TO syndra_enterprise_service;
