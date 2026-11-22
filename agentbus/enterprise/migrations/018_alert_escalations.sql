CREATE TABLE alert_escalations (
    tenant_id text NOT NULL,
    alert_id text NOT NULL,
    incident_id text NOT NULL,
    escalated_by text NOT NULL,
    escalated_at timestamptz NOT NULL,
    audit_sequence bigint NOT NULL CHECK (audit_sequence > 0),
    audit_digest text NOT NULL CHECK (audit_digest ~ '^[0-9a-f]{64}$'),
    trace_id text CHECK (trace_id ~ '^[0-9a-f]{32}$' AND trace_id <> repeat('0', 32)),
    PRIMARY KEY (tenant_id, alert_id),
    UNIQUE (tenant_id, incident_id),
    FOREIGN KEY (tenant_id, incident_id, alert_id) REFERENCES incident_alerts (tenant_id, incident_id, alert_id),
    FOREIGN KEY (tenant_id, escalated_by) REFERENCES principals (tenant_id, id)
);
SELECT apply_tenant_rls('alert_escalations'::regclass);
GRANT SELECT, INSERT ON alert_escalations TO syndra_enterprise_service;
