CREATE TABLE oidc_browser_flows (
    tenant_id text NOT NULL REFERENCES organizations(id),
    flow_digest text NOT NULL,
    state_digest text NOT NULL,
    nonce text NOT NULL,
    verifier text NOT NULL,
    expires_at timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, flow_digest)
);
SELECT apply_tenant_rls('oidc_browser_flows'::regclass);
GRANT SELECT,INSERT,DELETE ON oidc_browser_flows TO syndra_enterprise_service;

CREATE TABLE oidc_browser_sessions (
    tenant_id text NOT NULL,
    session_digest text NOT NULL,
    principal_id text NOT NULL,
    issuer text NOT NULL,
    subject text NOT NULL,
    expires_at timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, session_digest),
    FOREIGN KEY (tenant_id,principal_id) REFERENCES principals(tenant_id,id)
);
CREATE INDEX oidc_browser_sessions_principal ON oidc_browser_sessions(tenant_id,principal_id);
SELECT apply_tenant_rls('oidc_browser_sessions'::regclass);
GRANT SELECT,INSERT,DELETE ON oidc_browser_sessions TO syndra_enterprise_service;

CREATE FUNCTION revoke_browser_principal_sessions() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    DELETE FROM syndra_enterprise.oidc_browser_sessions
        WHERE tenant_id = NEW.tenant_id AND principal_id = NEW.id;
    RETURN NEW;
END;
$$;

CREATE TRIGGER revoke_browser_principal_sessions
AFTER UPDATE OF enabled,issuer,subject ON principals
FOR EACH ROW WHEN (
    OLD.enabled AND NOT NEW.enabled OR
    OLD.issuer IS DISTINCT FROM NEW.issuer OR OLD.subject IS DISTINCT FROM NEW.subject
)
EXECUTE FUNCTION revoke_browser_principal_sessions();

CREATE FUNCTION revoke_browser_organization_sessions() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    DELETE FROM syndra_enterprise.oidc_browser_sessions WHERE tenant_id = NEW.id;
    RETURN NEW;
END;
$$;

CREATE TRIGGER revoke_browser_organization_sessions
AFTER UPDATE OF enabled ON organizations
FOR EACH ROW WHEN (OLD.enabled AND NOT NEW.enabled)
EXECUTE FUNCTION revoke_browser_organization_sessions();
