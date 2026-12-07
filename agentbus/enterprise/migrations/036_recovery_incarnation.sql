-- No existing deployment is enrolled by this additive migration.
CREATE TABLE recovery_incarnation (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    incarnation text NOT NULL CHECK (incarnation ~ '^[0-9a-f]{32}$'),
    system_identifier bigint NOT NULL,
    database_oid oid NOT NULL,
    review_digest text NOT NULL CHECK (review_digest ~ '^[0-9a-f]{64}$')
);

-- The runtime can compare bindings but cannot mutate the operator's record.
-- Limit the definer to this one read and keep temporary objects out of name resolution.
CREATE FUNCTION runtime_recovery_binding()
RETURNS TABLE (incarnation text, system_identifier text, database_oid bigint, current_database_matches boolean)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT b.incarnation, b.system_identifier::text, b.database_oid::bigint,
           b.system_identifier = (SELECT p.system_identifier FROM pg_catalog.pg_control_system() p)
           AND b.database_oid = (SELECT d.oid FROM pg_catalog.pg_database d
                                 WHERE d.datname = pg_catalog.current_database())
    FROM syndra_enterprise.recovery_incarnation b
$$;

REVOKE ALL ON FUNCTION runtime_recovery_binding() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION runtime_recovery_binding() TO syndra_enterprise_service;
