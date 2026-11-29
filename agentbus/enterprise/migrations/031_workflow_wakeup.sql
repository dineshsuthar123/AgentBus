CREATE FUNCTION announce_runtime_change() RETURNS trigger LANGUAGE plpgsql
SET search_path = pg_catalog
AS $$
BEGIN
    PERFORM pg_notify('syndra_runtime_changed', '');
    RETURN NULL;
END;
$$;

CREATE TRIGGER runtime_queue_inserted AFTER INSERT ON runtime_jobs
FOR EACH STATEMENT EXECUTE FUNCTION announce_runtime_change();

CREATE TRIGGER runtime_queue_advanced AFTER UPDATE OF status ON runtime_jobs
FOR EACH ROW WHEN (OLD.status IS DISTINCT FROM NEW.status AND NEW.status <> 'running')
EXECUTE FUNCTION announce_runtime_change();

CREATE TRIGGER runtime_approval_added AFTER INSERT ON runtime_workflow_approvals
FOR EACH STATEMENT EXECUTE FUNCTION announce_runtime_change();

CREATE TRIGGER runtime_workflow_resumed AFTER UPDATE OF paused ON runtime_workflow_runs
FOR EACH ROW WHEN (OLD.paused AND NOT NEW.paused)
EXECUTE FUNCTION announce_runtime_change();

REVOKE ALL ON FUNCTION announce_runtime_change() FROM PUBLIC;
