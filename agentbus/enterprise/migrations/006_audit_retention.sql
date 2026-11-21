CREATE TABLE audit_retention_state (
    tenant_id text PRIMARY KEY REFERENCES organizations(id),
    retention_days integer CHECK (retention_days BETWEEN 1 AND 36500),
    retired_through bigint NOT NULL DEFAULT 0 CHECK (retired_through >= 0),
    retired_digest text NOT NULL DEFAULT '',
    CHECK ((retired_through = 0 AND retired_digest = '') OR
           (retired_through > 0 AND retired_digest ~ '^[0-9a-f]{64}$'))
);

CREATE TABLE audit_legal_holds (
    tenant_id text NOT NULL REFERENCES organizations(id),
    id text NOT NULL,
    from_sequence bigint NOT NULL CHECK (from_sequence > 0),
    through_sequence bigint CHECK (through_sequence >= from_sequence),
    case_reference text NOT NULL,
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    released_by text,
    released_at timestamptz,
    PRIMARY KEY (tenant_id,id),
    FOREIGN KEY (tenant_id,created_by) REFERENCES principals(tenant_id,id),
    FOREIGN KEY (tenant_id,released_by) REFERENCES principals(tenant_id,id),
    CHECK ((released_by IS NULL) = (released_at IS NULL))
);
CREATE INDEX audit_legal_holds_active ON audit_legal_holds (tenant_id,from_sequence) WHERE released_at IS NULL;

CREATE TABLE audit_anchors (
    tenant_id text NOT NULL REFERENCES organizations(id),
    sequence bigint NOT NULL CHECK (sequence > 0),
    digest text NOT NULL CHECK (digest ~ '^[0-9a-f]{64}$'),
    witness_id text NOT NULL,
    receipt jsonb NOT NULL,
    registered_by text NOT NULL,
    registered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id,sequence,witness_id),
    FOREIGN KEY (tenant_id,registered_by) REFERENCES principals(tenant_id,id)
);

CREATE TABLE audit_retirement_batches (
    tenant_id text NOT NULL REFERENCES organizations(id),
    first_sequence bigint NOT NULL,
    last_sequence bigint NOT NULL,
    witness_id text NOT NULL,
    retired_by text NOT NULL,
    retired_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id,last_sequence),
    FOREIGN KEY (tenant_id,last_sequence,witness_id) REFERENCES audit_anchors(tenant_id,sequence,witness_id),
    FOREIGN KEY (tenant_id,retired_by) REFERENCES principals(tenant_id,id),
    CHECK (first_sequence <= last_sequence)
);

SELECT apply_tenant_rls('audit_retention_state'::regclass);
SELECT apply_tenant_rls('audit_legal_holds'::regclass);
SELECT apply_tenant_rls('audit_anchors'::regclass);
SELECT apply_tenant_rls('audit_retirement_batches'::regclass);

GRANT SELECT ON audit_retention_state,audit_retirement_batches TO syndra_enterprise_service;
GRANT INSERT (tenant_id,retention_days), UPDATE (retention_days) ON audit_retention_state TO syndra_enterprise_service;
GRANT SELECT,INSERT ON audit_legal_holds,audit_anchors TO syndra_enterprise_service;
GRANT UPDATE (released_at,released_by) ON audit_legal_holds TO syndra_enterprise_service;

-- Keep arbitrary DELETE unavailable to the API database role. This boundary
-- repeats the hold, age and anchor checks before it deletes a bounded prefix.
CREATE FUNCTION retire_audit_prefix(
    p_through bigint, p_digest text, p_witness text, p_principal text
) RETURNS bigint
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, syndra_enterprise, pg_temp
AS $$
DECLARE
    tenant text := nullif(current_setting('syndra.tenant_id', true), '');
    retained_floor bigint;
    days integer;
    expired_before timestamptz;
    deleted bigint;
BEGIN
    PERFORM 1 FROM syndra_enterprise.organizations WHERE id = tenant AND enabled FOR UPDATE;
    IF NOT FOUND OR NOT EXISTS (
        SELECT 1 FROM syndra_enterprise.principals WHERE tenant_id = tenant AND id = p_principal AND role = 'owner' AND enabled
    ) THEN
        RAISE EXCEPTION 'Audit retirement requires an enabled tenant owner' USING ERRCODE = '42501';
    END IF;

    SELECT retired_through,retention_days INTO retained_floor,days
        FROM syndra_enterprise.audit_retention_state WHERE tenant_id = tenant;
    IF days IS NULL OR p_through <= retained_floor OR p_through - retained_floor > 1000 THEN
        RAISE EXCEPTION 'Audit retirement must be a configured bounded prefix' USING ERRCODE = '23514';
    END IF;
    expired_before := clock_timestamp() - make_interval(days => days);

    IF NOT EXISTS (
        SELECT 1 FROM syndra_enterprise.audit_anchors a
        JOIN syndra_enterprise.audit_events e USING (tenant_id,sequence,digest)
        WHERE a.tenant_id = tenant AND a.sequence = p_through
          AND a.witness_id = p_witness AND a.digest = p_digest
    ) THEN
        RAISE EXCEPTION 'Audit retirement requires the registered boundary anchor' USING ERRCODE = '23514';
    END IF;
    IF EXISTS (
        SELECT 1 FROM syndra_enterprise.audit_legal_holds
        WHERE tenant_id = tenant AND released_at IS NULL
          AND from_sequence <= p_through
          AND (audit_legal_holds.through_sequence IS NULL OR audit_legal_holds.through_sequence > retained_floor)
    ) OR EXISTS (
        SELECT 1 FROM syndra_enterprise.audit_events
        WHERE tenant_id = tenant AND sequence > retained_floor AND sequence <= p_through
          AND created_at >= expired_before
    ) THEN
        RAISE EXCEPTION 'Audit retirement crosses a legal hold or retention deadline' USING ERRCODE = '23514';
    END IF;

    DELETE FROM syndra_enterprise.audit_events WHERE tenant_id = tenant
        AND sequence > retained_floor AND sequence <= p_through;
    GET DIAGNOSTICS deleted = ROW_COUNT;
    IF deleted <> p_through - retained_floor THEN
        RAISE EXCEPTION 'Audit retirement would cross an unrecorded gap' USING ERRCODE = '23514';
    END IF;

    INSERT INTO syndra_enterprise.audit_retirement_batches (tenant_id,first_sequence,last_sequence,witness_id,retired_by)
        VALUES (tenant,retained_floor + 1,p_through,p_witness,p_principal);
    UPDATE syndra_enterprise.audit_retention_state SET retired_through = p_through, retired_digest = p_digest
        WHERE tenant_id = tenant;
    RETURN deleted;
END;
$$;
REVOKE ALL ON FUNCTION retire_audit_prefix(bigint,text,text,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION retire_audit_prefix(bigint,text,text,text) TO syndra_enterprise_service;
