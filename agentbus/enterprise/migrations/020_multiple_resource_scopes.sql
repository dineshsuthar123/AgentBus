CREATE TABLE principal_additional_resource_scopes (
    tenant_id text NOT NULL,
    principal_id text NOT NULL,
    project text NOT NULL,
    environment text,
    UNIQUE NULLS NOT DISTINCT (tenant_id,principal_id,project,environment),
    FOREIGN KEY (tenant_id,principal_id)
        REFERENCES principal_resource_scopes(tenant_id,principal_id) ON DELETE CASCADE
);
SELECT apply_tenant_rls('principal_additional_resource_scopes'::regclass);
GRANT SELECT,INSERT,DELETE ON principal_additional_resource_scopes TO syndra_enterprise_service;

-- A missing anchor means organization-wide access. All additional grants require an anchor.
CREATE FUNCTION principal_resource_permitted(text,text,text,text) RETURNS boolean
LANGUAGE sql STABLE SET search_path = syndra_enterprise, pg_catalog AS $$
    SELECT coalesce($1 = nullif(current_setting('syndra.tenant_id', true), ''), false)
        AND $3 IS NOT NULL AND $4 IS NOT NULL
        AND EXISTS (SELECT 1 FROM principals p WHERE (p.tenant_id,p.id) = ($1,$2) AND p.enabled)
        AND NOT EXISTS (
            SELECT 1 FROM principal_resource_scopes s
            WHERE (s.tenant_id,s.principal_id) = ($1,$2)
                AND NOT (s.project = $3 AND (s.environment IS NULL OR s.environment = $4))
                AND NOT EXISTS (
                    SELECT 1 FROM principal_additional_resource_scopes a
                    WHERE (a.tenant_id,a.principal_id) = ($1,$2)
                        AND a.project = $3 AND (a.environment IS NULL OR a.environment = $4)
                )
        )
$$;
REVOKE ALL ON FUNCTION principal_resource_permitted(text,text,text,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION principal_resource_permitted(text,text,text,text) TO syndra_enterprise_service;
