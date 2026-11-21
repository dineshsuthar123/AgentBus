ALTER TABLE principals
    ADD COLUMN scim_profile jsonb NOT NULL DEFAULT '{}'::jsonb,
    ADD COLUMN scim_revision bigint NOT NULL DEFAULT 1,
    ADD COLUMN scim_updated_at timestamptz,
    ADD COLUMN scim_deleted_at timestamptz;

CREATE INDEX scim_user_name_search ON principals (tenant_id, lower(scim_user_name))
    WHERE scim_user_name IS NOT NULL;

-- Disabling a principal outside SCIM still changes the resource observed by IdPs.
CREATE FUNCTION touch_scim_user() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.scim_user_name IS NOT NULL AND (
        NEW.enabled, NEW.scim_user_name, NEW.scim_external_id, NEW.scim_profile
    ) IS DISTINCT FROM (
        OLD.enabled, OLD.scim_user_name, OLD.scim_external_id, OLD.scim_profile
    ) THEN
        NEW.scim_revision := OLD.scim_revision + 1;
        NEW.scim_updated_at := clock_timestamp();
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER touch_scim_user
    BEFORE UPDATE ON principals FOR EACH ROW EXECUTE FUNCTION touch_scim_user();

CREATE TABLE scim_groups (
    tenant_id text NOT NULL REFERENCES organizations(id),
    id text NOT NULL,
    display_name text NOT NULL,
    external_id text,
    revision bigint NOT NULL DEFAULT 1,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, id),
    UNIQUE (tenant_id, external_id)
);

CREATE TABLE scim_group_members (
    tenant_id text NOT NULL,
    group_id text NOT NULL,
    principal_id text NOT NULL,
    PRIMARY KEY (tenant_id, group_id, principal_id),
    FOREIGN KEY (tenant_id, group_id) REFERENCES scim_groups(tenant_id, id) ON DELETE CASCADE,
    FOREIGN KEY (tenant_id, principal_id) REFERENCES principals(tenant_id, id)
);
CREATE INDEX scim_members_by_principal ON scim_group_members (tenant_id, principal_id, group_id);

CREATE TABLE scim_credentials (
    tenant_id text NOT NULL,
    id text NOT NULL,
    principal_id text NOT NULL,
    label text NOT NULL,
    token_digest text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    PRIMARY KEY (tenant_id, id),
    UNIQUE (tenant_id, token_digest),
    FOREIGN KEY (tenant_id, principal_id) REFERENCES principals(tenant_id, id)
);

SELECT apply_tenant_rls('scim_groups'::regclass);
SELECT apply_tenant_rls('scim_group_members'::regclass);
SELECT apply_tenant_rls('scim_credentials'::regclass);

GRANT SELECT, INSERT, UPDATE, DELETE ON scim_groups TO syndra_enterprise_service;
GRANT SELECT, INSERT, DELETE ON scim_group_members TO syndra_enterprise_service;
GRANT SELECT, INSERT, UPDATE ON scim_credentials TO syndra_enterprise_service;
