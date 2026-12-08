CREATE TABLE siem_collectors (
    tenant_id text NOT NULL REFERENCES organizations(id),
    id text NOT NULL,
    config_digest text NOT NULL CHECK (config_digest ~ '^[0-9a-f]{64}$'),
    enabled boolean NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, id)
);
SELECT apply_tenant_rls('siem_collectors'::regclass);
GRANT SELECT, INSERT, UPDATE (enabled, updated_at)
    ON siem_collectors TO syndra_enterprise_service;

CREATE TABLE siem_deliveries (
    tenant_id text NOT NULL,
    collector_id text NOT NULL,
    sequence bigint NOT NULL CHECK (sequence > 0),
    state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'sending', 'delivered', 'dead')),
    payload jsonb,
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    due_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    lease_until timestamptz,
    lease_token uuid,
    last_attempt_at timestamptz,
    last_status integer CHECK (last_status BETWEEN 100 AND 599),
    last_error text,
    finished_at timestamptz,
    PRIMARY KEY (tenant_id, collector_id, sequence),
    FOREIGN KEY (tenant_id, collector_id) REFERENCES siem_collectors(tenant_id, id),
    CHECK ((state = 'sending') = (lease_token IS NOT NULL)),
    CHECK ((state = 'sending') = (lease_until IS NOT NULL)),
    CHECK ((state = 'delivered') = (payload IS NULL)),
    CHECK ((state IN ('dead', 'delivered')) = (finished_at IS NOT NULL))
);
SELECT apply_tenant_rls('siem_deliveries'::regclass);
GRANT SELECT, UPDATE (state, payload, attempts, due_at, lease_until, lease_token,
                     last_attempt_at, last_status, last_error, finished_at)
    ON siem_deliveries TO syndra_enterprise_service;

CREATE INDEX siem_deliveries_pending
    ON siem_deliveries (tenant_id, due_at, collector_id, sequence) WHERE state = 'pending';
CREATE INDEX siem_deliveries_expired
    ON siem_deliveries (tenant_id, lease_until, collector_id, sequence) WHERE state = 'sending';
CREATE INDEX siem_deliveries_status
    ON siem_deliveries (tenant_id, collector_id, state, sequence DESC);

CREATE FUNCTION enqueue_siem_deliveries() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, syndra_enterprise, pg_temp
AS $$
BEGIN
    INSERT INTO syndra_enterprise.siem_deliveries (tenant_id, collector_id, sequence, payload)
    SELECT NEW.tenant_id, collector.id, NEW.sequence, jsonb_build_object(
        'tenant_id', NEW.tenant_id,
        'sequence', NEW.sequence,
        'created_at', NEW.created_at,
        'kind', NEW.kind,
        'actor_id', NEW.actor_id,
        'target_id', NEW.target_id,
        'digest', NEW.digest,
        'previous_digest', NEW.previous_digest
    )
    FROM syndra_enterprise.siem_collectors AS collector
    WHERE collector.tenant_id = NEW.tenant_id AND collector.enabled;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION enqueue_siem_deliveries() FROM PUBLIC;

CREATE TRIGGER enqueue_siem_deliveries
AFTER INSERT ON audit_events FOR EACH ROW EXECUTE FUNCTION enqueue_siem_deliveries();
