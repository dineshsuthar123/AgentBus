-- The event ledger remains authoritative. Only enrolled organizations require
-- completed Merkle checkpoints and archive custody before ordinary retirement.
CREATE TABLE audit_merkle_streams (
    tenant_id text PRIMARY KEY REFERENCES organizations(id),
    witness_stream text NOT NULL,
    indexed_size bigint NOT NULL DEFAULT 0 CHECK (indexed_size >= 0),
    indexed_digest text NOT NULL DEFAULT '',
    published_size bigint NOT NULL DEFAULT 0 CHECK (published_size BETWEEN 0 AND indexed_size),
    CHECK ((indexed_size = 0 AND indexed_digest = '') OR
           (indexed_size > 0 AND indexed_digest ~ '^[a-f0-9]{64}$'))
);

CREATE TABLE audit_merkle_nodes (
    tenant_id text NOT NULL REFERENCES audit_merkle_streams(tenant_id),
    height smallint NOT NULL CHECK (height BETWEEN 0 AND 62),
    node_index bigint NOT NULL CHECK (node_index >= 0),
    digest bytea NOT NULL CHECK (octet_length(digest) = 32),
    PRIMARY KEY (tenant_id,height,node_index)
) PARTITION BY HASH (tenant_id);

CREATE TABLE audit_merkle_nodes_0 PARTITION OF audit_merkle_nodes FOR VALUES WITH (MODULUS 4, REMAINDER 0);
CREATE TABLE audit_merkle_nodes_1 PARTITION OF audit_merkle_nodes FOR VALUES WITH (MODULUS 4, REMAINDER 1);
CREATE TABLE audit_merkle_nodes_2 PARTITION OF audit_merkle_nodes FOR VALUES WITH (MODULUS 4, REMAINDER 2);
CREATE TABLE audit_merkle_nodes_3 PARTITION OF audit_merkle_nodes FOR VALUES WITH (MODULUS 4, REMAINDER 3);

CREATE TABLE audit_merkle_publications (
    tenant_id text NOT NULL REFERENCES audit_merkle_streams(tenant_id),
    tree_size bigint NOT NULL CHECK (tree_size > 0),
    previous_size bigint NOT NULL CHECK (previous_size BETWEEN 0 AND tree_size - 1),
    archive_digest text NOT NULL CHECK (archive_digest ~ '^[a-f0-9]{64}$'),
    receipt jsonb NOT NULL,
    published_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id,tree_size)
);

SELECT apply_tenant_rls('audit_merkle_streams'::regclass);
SELECT apply_tenant_rls('audit_merkle_nodes'::regclass);
SELECT apply_tenant_rls('audit_merkle_publications'::regclass);
GRANT SELECT,INSERT ON audit_merkle_streams,audit_merkle_nodes,audit_merkle_publications TO syndra_enterprise_service;
GRANT UPDATE (indexed_size,indexed_digest,published_size) ON audit_merkle_streams TO syndra_enterprise_service;

CREATE FUNCTION require_audit_merkle_publication() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, syndra_enterprise, pg_temp AS $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM audit_merkle_streams s
        WHERE s.tenant_id = NEW.tenant_id AND s.published_size < NEW.retired_through
    ) THEN
        RAISE EXCEPTION 'Audit retirement crosses the witnessed archive boundary'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION require_audit_merkle_publication() FROM PUBLIC;
CREATE TRIGGER audit_merkle_retention_boundary
    BEFORE INSERT OR UPDATE OF retired_through ON audit_retention_state
    FOR EACH ROW EXECUTE FUNCTION require_audit_merkle_publication();
