CREATE TABLE organization_dispatch_epochs (
    tenant_id text PRIMARY KEY REFERENCES organizations(id),
    dispatch_epoch bigint NOT NULL CHECK (dispatch_epoch > 0)
);
SELECT apply_tenant_rls('organization_dispatch_epochs'::regclass);
GRANT SELECT ON organization_dispatch_epochs TO syndra_enterprise_service;

CREATE FUNCTION advance_dispatch_epoch() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = syndra_enterprise, pg_catalog AS $$
BEGIN
    IF NEW.id IS DISTINCT FROM nullif(current_setting('syndra.tenant_id', true), '') THEN
        RAISE EXCEPTION 'Dispatch epoch update requires the current tenant' USING ERRCODE = '23514';
    END IF;
    INSERT INTO organization_dispatch_epochs (tenant_id, dispatch_epoch)
    VALUES (NEW.id, 1)
    ON CONFLICT (tenant_id) DO UPDATE
    SET dispatch_epoch = organization_dispatch_epochs.dispatch_epoch + 1;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION advance_dispatch_epoch() FROM PUBLIC;

CREATE TRIGGER organization_dispatch_epoch
AFTER UPDATE OF enabled, action_lockdown ON organizations
FOR EACH ROW WHEN ((NEW.enabled, NEW.action_lockdown) IS DISTINCT FROM (OLD.enabled, OLD.action_lockdown))
EXECUTE FUNCTION advance_dispatch_epoch();

-- A sidecar keeps the immutable intent's existing row shape for older binaries.
CREATE TABLE verified_effect_authority (
    tenant_id text NOT NULL,
    action_id text NOT NULL,
    dispatch_epoch bigint NOT NULL CHECK (dispatch_epoch >= 0),
    PRIMARY KEY (tenant_id, action_id),
    FOREIGN KEY (tenant_id, action_id) REFERENCES verified_effect_intents (tenant_id, action_id)
);
SELECT apply_tenant_rls('verified_effect_authority'::regclass);
GRANT SELECT ON verified_effect_authority TO syndra_enterprise_service;

CREATE FUNCTION bind_verified_effect_epoch() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = syndra_enterprise, pg_catalog AS $$
DECLARE current_epoch bigint;
BEGIN
    IF NEW.tenant_id IS DISTINCT FROM nullif(current_setting('syndra.tenant_id', true), '') THEN
        RAISE EXCEPTION 'Verified effect has no tenant authority' USING ERRCODE = '23514';
    END IF;
    PERFORM 1 FROM organizations
    WHERE id = NEW.tenant_id AND enabled AND NOT action_lockdown FOR KEY SHARE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Verified effect has no current dispatch authority' USING ERRCODE = '23514';
    END IF;
    SELECT COALESCE((
        SELECT dispatch_epoch FROM organization_dispatch_epochs WHERE tenant_id = NEW.tenant_id
    ), 0) INTO current_epoch;
    INSERT INTO verified_effect_authority VALUES (NEW.tenant_id, NEW.action_id, current_epoch);
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION bind_verified_effect_epoch() FROM PUBLIC;

CREATE TRIGGER verified_effect_intent_epoch
AFTER INSERT ON verified_effect_intents
FOR EACH ROW EXECUTE FUNCTION bind_verified_effect_epoch();

CREATE FUNCTION reject_stale_verified_effect_marker() RETURNS trigger
LANGUAGE plpgsql SET search_path = syndra_enterprise, pg_catalog AS $$
DECLARE current_epoch bigint;
BEGIN
    IF OLD.verification_dispatched_at IS NOT NULL THEN
        IF NEW.verification_dispatched_at IS DISTINCT FROM OLD.verification_dispatched_at THEN
            RAISE EXCEPTION 'Verified effect dispatch marker is immutable' USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.channel <> 'verified_effect' OR NEW.verification_dispatched_at IS NULL THEN
        RETURN NEW;
    END IF;
    PERFORM 1 FROM organizations
    WHERE id = NEW.tenant_id AND enabled AND NOT action_lockdown FOR KEY SHARE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Verified effect has no current dispatch authority' USING ERRCODE = '23514';
    END IF;
    SELECT COALESCE((
        SELECT dispatch_epoch FROM organization_dispatch_epochs WHERE tenant_id = NEW.tenant_id
    ), 0) INTO current_epoch;
    IF NOT EXISTS (
        SELECT 1 FROM verified_effect_authority
        WHERE tenant_id = NEW.tenant_id AND action_id = NEW.action_id AND dispatch_epoch = current_epoch
    ) THEN
        RAISE EXCEPTION 'Verified effect dispatch epoch is stale or missing' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION reject_stale_verified_effect_marker() FROM PUBLIC;

CREATE TRIGGER verified_effect_dispatch_epoch
BEFORE UPDATE OF verification_dispatched_at ON action_reconciliation_outbox
FOR EACH ROW EXECUTE FUNCTION reject_stale_verified_effect_marker();
