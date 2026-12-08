CREATE TABLE gateway_request_windows (
    tenant_id text NOT NULL REFERENCES organizations(id),
    connector_name text NOT NULL CHECK (connector_name ~ '^[a-z0-9][a-z0-9_-]{0,63}$'),
    window_minute bigint NOT NULL CHECK (window_minute >= 0),
    request_count integer NOT NULL CHECK (request_count BETWEEN 0 AND 10000),
    request_limit integer NOT NULL CHECK (request_limit BETWEEN 1 AND 10000),
    PRIMARY KEY (tenant_id, connector_name)
);
SELECT apply_tenant_rls('gateway_request_windows'::regclass);
GRANT SELECT, INSERT ON gateway_request_windows TO syndra_enterprise_service;
GRANT UPDATE (window_minute, request_count, request_limit)
    ON gateway_request_windows TO syndra_enterprise_service;

CREATE FUNCTION account_gateway_request(p_tenant text, p_connector text, configured_limit integer)
RETURNS integer
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, syndra_enterprise
AS $function$
DECLARE
    bucket gateway_request_windows%ROWTYPE;
    now_seconds numeric;
    current_minute bigint;
    effective_limit integer;
BEGIN
    IF configured_limit IS NULL OR configured_limit NOT BETWEEN 1 AND 10000 THEN
        RAISE EXCEPTION 'Invalid MCP request budget';
    END IF;

    INSERT INTO gateway_request_windows (
        tenant_id, connector_name, window_minute, request_count, request_limit
    )
    VALUES (p_tenant, p_connector, floor(EXTRACT(EPOCH FROM clock_timestamp()) / 60), 0, configured_limit)
    ON CONFLICT (tenant_id, connector_name) DO NOTHING;

    SELECT * INTO STRICT bucket
    FROM gateway_request_windows
    WHERE tenant_id = p_tenant AND connector_name = p_connector
    FOR UPDATE;

    -- Read database time after taking the row lock so a rolled window is charged
    -- correctly even when an older request was waiting for admission.
    now_seconds := EXTRACT(EPOCH FROM clock_timestamp());
    current_minute := floor(now_seconds / 60);
    IF current_minute < bucket.window_minute THEN
        -- A clock correction must never reopen prior capacity.
        RETURN 60;
    END IF;

    IF current_minute > bucket.window_minute THEN
        UPDATE gateway_request_windows
        SET window_minute = current_minute, request_count = 1, request_limit = configured_limit
        WHERE tenant_id = p_tenant AND connector_name = p_connector;
        RETURN 0;
    END IF;

    -- Retain stricter limits seen during mixed-version rolling restarts.
    effective_limit := least(configured_limit, bucket.request_limit);
    IF bucket.request_count >= effective_limit THEN
        IF effective_limit < bucket.request_limit THEN
            UPDATE gateway_request_windows SET request_limit = effective_limit
            WHERE tenant_id = p_tenant AND connector_name = p_connector;
        END IF;
        RETURN ceil((current_minute + 1) * 60 - now_seconds)::integer;
    END IF;

    UPDATE gateway_request_windows
    SET request_count = bucket.request_count + 1, request_limit = effective_limit
    WHERE tenant_id = p_tenant AND connector_name = p_connector;
    RETURN 0;
END
$function$;

REVOKE ALL ON FUNCTION account_gateway_request(text, text, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION account_gateway_request(text, text, integer) TO syndra_enterprise_service;
