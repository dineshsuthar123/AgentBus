CREATE TABLE security_incidents (
    tenant_id text NOT NULL REFERENCES organizations(id),
    id text NOT NULL,
    title text NOT NULL,
    assignee_id text,
    state text NOT NULL CHECK (state IN ('OPEN','INVESTIGATING','RESOLVED')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id,id),
    FOREIGN KEY (tenant_id,assignee_id) REFERENCES principals(tenant_id,id)
);
CREATE TABLE incident_alerts (
    tenant_id text NOT NULL,
    incident_id text NOT NULL,
    alert_id text NOT NULL,
    PRIMARY KEY (tenant_id,incident_id,alert_id),
    FOREIGN KEY (tenant_id,incident_id) REFERENCES security_incidents(tenant_id,id),
    FOREIGN KEY (tenant_id,alert_id) REFERENCES security_alerts(tenant_id,id)
);
SELECT apply_tenant_rls('security_incidents'::regclass);
SELECT apply_tenant_rls('incident_alerts'::regclass);
GRANT SELECT,INSERT,UPDATE ON security_incidents TO syndra_enterprise_service;
GRANT SELECT,INSERT ON incident_alerts TO syndra_enterprise_service;
CREATE INDEX security_incidents_list ON security_incidents(tenant_id,updated_at DESC,id DESC);
