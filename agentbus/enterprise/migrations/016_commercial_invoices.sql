ALTER TABLE enterprise_subscriptions ADD COLUMN seat_limit integer
    GENERATED ALWAYS AS (CASE plan WHEN 'evaluation' THEN 5 WHEN 'business' THEN 250 END) STORED NOT NULL;

CREATE INDEX principals_active_human_seats ON principals (tenant_id)
    WHERE enabled AND role <> 'service_agent';

CREATE FUNCTION enforce_human_seat_limit() RETURNS trigger
LANGUAGE plpgsql SET search_path = syndra_enterprise, pg_catalog AS $$
DECLARE
    maximum integer;
    used_seats bigint;
BEGIN
    IF NOT NEW.enabled OR NEW.role = 'service_agent'
       OR (TG_OP = 'UPDATE' AND OLD.enabled AND OLD.role <> 'service_agent') THEN
        RETURN NULL;
    END IF;

    -- This lock shares the subscription and membership writers' serialization point.
    -- NO KEY UPDATE permits the organization foreign key check in concurrent inserts.
    PERFORM 1 FROM organizations WHERE id = NEW.tenant_id FOR NO KEY UPDATE;
    SELECT seat_limit INTO maximum FROM enterprise_subscriptions WHERE tenant_id = NEW.tenant_id;
    IF maximum IS NOT NULL THEN
        SELECT count(*) INTO used_seats FROM principals
        WHERE tenant_id = NEW.tenant_id AND enabled AND role <> 'service_agent';
        IF used_seats > maximum THEN
            RAISE check_violation USING
                CONSTRAINT = 'enterprise_human_seat_limit',
                MESSAGE = 'Plan human seat limit is exhausted';
        END IF;
    END IF;
    RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION enforce_human_seat_limit() FROM PUBLIC;
CREATE TRIGGER enforce_human_seat_limit
    AFTER INSERT OR UPDATE OF enabled, role ON principals
    FOR EACH ROW EXECUTE FUNCTION enforce_human_seat_limit();

CREATE TABLE enterprise_invoices (
    tenant_id text NOT NULL REFERENCES organizations(id),
    month date NOT NULL CHECK (extract(day FROM month) = 1),
    status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'open', 'test_paid', 'void')),
    currency text NOT NULL CHECK (currency = 'USD'),
    dispatches bigint NOT NULL CHECK (dispatches >= 0),
    unit_amount_minor integer NOT NULL CHECK (unit_amount_minor >= 0),
    amount_minor bigint GENERATED ALWAYS AS (dispatches * unit_amount_minor) STORED,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finalized_at timestamptz,
    test_paid_at timestamptz,
    voided_at timestamptz,
    test_payment_id text,
    payment_key_digest text,
    PRIMARY KEY (tenant_id,month),
    UNIQUE (tenant_id,payment_key_digest),
    CHECK (status NOT IN ('open', 'test_paid') OR finalized_at IS NOT NULL),
    CHECK (status <> 'draft' OR finalized_at IS NULL),
    CHECK ((status = 'test_paid') = (test_paid_at IS NOT NULL)),
    CHECK ((status = 'test_paid') = (test_payment_id IS NOT NULL)),
    CHECK ((status = 'test_paid') = (payment_key_digest IS NOT NULL)),
    CHECK ((status = 'void') = (voided_at IS NOT NULL))
);

SELECT apply_tenant_rls('enterprise_invoices'::regclass);
GRANT SELECT ON enterprise_invoices TO syndra_enterprise_service;
GRANT INSERT (tenant_id,month,currency,dispatches,unit_amount_minor) ON enterprise_invoices TO syndra_enterprise_service;
GRANT UPDATE (status,finalized_at,test_paid_at,voided_at,test_payment_id,payment_key_digest)
    ON enterprise_invoices TO syndra_enterprise_service;
