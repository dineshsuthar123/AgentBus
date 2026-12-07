CREATE TABLE runtime_model_requests (
    tenant_id text NOT NULL,
    job_id text NOT NULL,
    request_id text NOT NULL,
    request_digest text NOT NULL CHECK (request_digest ~ '^[0-9a-f]{64}$'),
    credential_id text,
    issuer text,
    subject text,
    identity_expires_at bigint,
    PRIMARY KEY (tenant_id, job_id),
    UNIQUE (tenant_id, request_id),
    FOREIGN KEY (tenant_id, job_id) REFERENCES runtime_jobs(tenant_id, id),
    FOREIGN KEY (tenant_id, request_id) REFERENCES model_requests(tenant_id, id),
    CHECK (
        (credential_id IS NOT NULL AND issuer IS NULL AND subject IS NULL AND identity_expires_at IS NULL)
        OR (credential_id IS NULL AND issuer IS NOT NULL AND subject IS NOT NULL AND identity_expires_at IS NOT NULL)
    )
);
SELECT apply_tenant_rls('runtime_model_requests'::regclass);
GRANT SELECT, INSERT ON runtime_model_requests TO syndra_enterprise_service;

-- A previous API binary may still try to dispatch the reservation directly.
-- The worker marks its exact job in the same transaction as the broker's dispatch.
CREATE FUNCTION guard_workflow_model_dispatch() RETURNS trigger
LANGUAGE plpgsql SET search_path = syndra_enterprise, pg_catalog AS $$
BEGIN
    IF OLD.state = 'reserved' AND NEW.state = 'dispatched' AND EXISTS (
        SELECT 1 FROM runtime_model_requests b
        WHERE (b.tenant_id, b.request_id) = (OLD.tenant_id, OLD.id)
          AND NOT EXISTS (
              SELECT 1
              FROM runtime_jobs j JOIN runtime_workflow_runs r
                ON (r.tenant_id, r.id) = (j.tenant_id, j.workflow_run_id)
              WHERE (j.tenant_id, j.id) = (b.tenant_id, b.job_id)
                AND b.request_digest = OLD.request_digest
                AND j.kind = 'model.reservation.execute.v1'
                AND j.requester_id = OLD.principal_id AND r.requester_agent_id = OLD.agent_id
                AND j.status = 'running' AND j.effect_started AND NOT j.cancel_requested
                AND j.lease_expires_at > clock_timestamp()
                AND r.status = 'running' AND NOT r.paused AND NOT r.cancel_requested
                AND r.deadline_at > clock_timestamp()
          )
    ) THEN
        RAISE EXCEPTION 'The model reservation belongs to a guarded workflow step' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER model_workflow_dispatch_guard
BEFORE UPDATE OF state ON model_requests
FOR EACH ROW EXECUTE FUNCTION guard_workflow_model_dispatch();
