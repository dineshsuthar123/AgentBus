ALTER TABLE runtime_workflow_runs
    ADD COLUMN requester_agent_id text,
    ADD COLUMN deadline_seconds integer NOT NULL DEFAULT 3600 CHECK (deadline_seconds BETWEEN 1 AND 86400),
    ADD COLUMN deadline_at timestamptz,
    ADD COLUMN stop_reason text CHECK (stop_reason IN ('deadline_exceeded', 'requester_revoked')),
    ADD CONSTRAINT runtime_workflow_requester_agent_fk FOREIGN KEY (tenant_id, requester_agent_id)
        REFERENCES agents(tenant_id, id);

UPDATE runtime_workflow_runs SET deadline_at = created_at + make_interval(secs => deadline_seconds);
UPDATE runtime_workflow_runs AS r SET requester_agent_id = a.id
FROM agents AS a
WHERE a.tenant_id = r.tenant_id AND r.requester_id = 'agent.' || a.id;
ALTER TABLE runtime_workflow_runs ALTER COLUMN deadline_at
    SET DEFAULT (clock_timestamp() + interval '1 hour');
ALTER TABLE runtime_workflow_runs ALTER COLUMN deadline_at SET NOT NULL;

CREATE INDEX runtime_workflow_active_authority
    ON runtime_workflow_runs (tenant_id, deadline_at, id) WHERE status = 'running' AND NOT cancel_requested;
