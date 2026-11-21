ALTER TABLE organizations ADD COLUMN action_lockdown boolean NOT NULL DEFAULT false;
ALTER TABLE organizations ADD COLUMN lockdown_at timestamptz;
GRANT UPDATE (action_lockdown,lockdown_at) ON organizations TO syndra_enterprise_service;

CREATE TABLE action_reconciliation_outbox (
    tenant_id text NOT NULL,
    action_id text NOT NULL,
    channel text NOT NULL CHECK (channel IN ('counter','mcp','observer','external')),
    available_at timestamptz NOT NULL,
    traceparent text CHECK (char_length(traceparent) <= 128),
    processed_at timestamptz,
    PRIMARY KEY (tenant_id,action_id),
    FOREIGN KEY (tenant_id,action_id) REFERENCES actions(tenant_id,id)
);
INSERT INTO action_reconciliation_outbox (tenant_id,action_id,channel,available_at)
SELECT tenant_id,id,
    CASE WHEN operation = 'postgres.counter.set' THEN 'counter'
         WHEN operation IN ('git.ref.verify','http.document.verify') THEN 'observer'
         WHEN resource LIKE 'mcp:%' THEN 'mcp' ELSE 'external' END,
    COALESCE(dispatched_at,created_at) + CASE WHEN operation = 'postgres.counter.set'
        THEN interval '3 seconds' ELSE interval '10 minutes' END
FROM actions WHERE state = 'DISPATCHED';
CREATE INDEX action_reconciliation_due ON action_reconciliation_outbox (tenant_id,available_at,action_id)
    WHERE processed_at IS NULL;
SELECT apply_tenant_rls('action_reconciliation_outbox'::regclass);
GRANT SELECT,INSERT ON action_reconciliation_outbox TO syndra_enterprise_service;
GRANT UPDATE (processed_at) ON action_reconciliation_outbox TO syndra_enterprise_service;

CREATE TABLE verification_counter_history (
    tenant_id text NOT NULL,
    resource text NOT NULL,
    revision bigint NOT NULL,
    value bigint NOT NULL,
    action_id text NOT NULL,
    PRIMARY KEY (tenant_id,resource,revision),
    UNIQUE (tenant_id,action_id),
    FOREIGN KEY (tenant_id,resource) REFERENCES verification_counters(tenant_id,resource),
    FOREIGN KEY (tenant_id,action_id) REFERENCES actions(tenant_id,id)
);
INSERT INTO verification_counter_history (tenant_id,resource,revision,value,action_id)
SELECT tenant_id,resource,revision,value,last_action_id FROM verification_counters WHERE last_action_id IS NOT NULL;
SELECT apply_tenant_rls('verification_counter_history'::regclass);
GRANT SELECT,INSERT ON verification_counter_history TO syndra_enterprise_service;

CREATE FUNCTION capture_counter_revision() RETURNS trigger
    LANGUAGE plpgsql SET search_path = syndra_enterprise, pg_catalog AS $$
BEGIN
    IF NEW.last_action_id IS NULL THEN
        RAISE EXCEPTION 'Counter revision requires a dispatch marker';
    END IF;
    INSERT INTO verification_counter_history (tenant_id,resource,revision,value,action_id)
    VALUES (NEW.tenant_id,NEW.resource,NEW.revision,NEW.value,NEW.last_action_id);
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION capture_counter_revision() FROM PUBLIC;
CREATE TRIGGER capture_counter_revision AFTER INSERT OR UPDATE ON verification_counters
    FOR EACH ROW EXECUTE FUNCTION capture_counter_revision();
