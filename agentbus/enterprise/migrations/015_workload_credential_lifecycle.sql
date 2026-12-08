CREATE INDEX credentials_agent_creation ON credentials (tenant_id,agent_id,created_at DESC,id DESC)
    WHERE agent_id IS NOT NULL;

CREATE FUNCTION revoke_disabled_agent_authority() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    UPDATE syndra_enterprise.credentials SET revoked_at=clock_timestamp()
        WHERE tenant_id=NEW.tenant_id AND agent_id=NEW.id AND revoked_at IS NULL;
    DELETE FROM syndra_enterprise.oidc_workloads WHERE tenant_id=NEW.tenant_id AND agent_id=NEW.id;
    RETURN NEW;
END;
$$;

CREATE TRIGGER revoke_disabled_agent_authority
AFTER UPDATE OF enabled ON agents
FOR EACH ROW WHEN (OLD.enabled AND NOT NEW.enabled)
EXECUTE FUNCTION revoke_disabled_agent_authority();
