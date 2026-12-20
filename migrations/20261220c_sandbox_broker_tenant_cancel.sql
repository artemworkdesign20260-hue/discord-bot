-- Tenant-scoped cancellation request API.
-- Apply after 20261220a and 20261220b worker procedure migrations.
-- A tenant API login is mapped to one immutable tenant through
-- sandbox_broker_tenant_principals; caller-supplied tenant IDs are not accepted.

CREATE OR REPLACE FUNCTION sandbox_broker_cancel_own_job(p_job_id TEXT)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $tenant_cancel$
DECLARE
    bound_tenant TEXT;
    current_job RECORD;
    next_revision BIGINT;
    cancelled_record JSONB;
BEGIN
    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$' THEN
        RAISE EXCEPTION 'job ID is invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT tenant_id INTO bound_tenant
    FROM public.sandbox_broker_tenant_principals
    WHERE database_role = session_user;

    IF bound_tenant IS NULL THEN
        RAISE EXCEPTION 'database principal is not bound to a broker tenant'
            USING ERRCODE = '42501';
    END IF;

    SELECT job_id, state, revision, record, lease_owner, cancel_requested
    INTO current_job
    FROM public.sandbox_broker_jobs
    WHERE tenant_id = bound_tenant AND job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN FALSE;
    END IF;

    IF current_job.state NOT IN (
        'QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING'
    ) THEN
        RETURN FALSE;
    END IF;

    -- Repeated requests preserve the original deadline and remain idempotent.
    IF current_job.cancel_requested THEN
        RETURN TRUE;
    END IF;

    IF current_job.state = 'QUEUED' AND current_job.lease_owner IS NULL THEN
        next_revision := current_job.revision + 1;
        cancelled_record := jsonb_set(
            jsonb_set(current_job.record, '{state}', to_jsonb('CANCELLED'::TEXT), TRUE),
            '{revision}', to_jsonb(next_revision), TRUE
        );

        UPDATE public.sandbox_broker_jobs
        SET state = 'CANCELLED',
            revision = next_revision,
            record = cancelled_record,
            cancel_requested = TRUE,
            cancel_requested_at = now(),
            cancellation_deadline_at = now() + interval '300 seconds',
            updated_at = now()
        WHERE tenant_id = bound_tenant
          AND job_id = p_job_id
          AND revision = current_job.revision
          AND lease_owner IS NULL;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'queued broker job changed during cancellation'
                USING ERRCODE = '40001';
        END IF;
        RETURN TRUE;
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET cancel_requested = TRUE,
        cancel_requested_at = now(),
        cancellation_deadline_at = now() + interval '300 seconds',
        updated_at = now()
    WHERE tenant_id = bound_tenant
      AND job_id = p_job_id
      AND revision = current_job.revision;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'broker job changed during cancellation'
            USING ERRCODE = '40001';
    END IF;

    RETURN TRUE;
END;
$tenant_cancel$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_api_owner;
ALTER FUNCTION sandbox_broker_cancel_own_job(TEXT)
    OWNER TO sandbox_broker_api_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_api_owner;

REVOKE ALL ON FUNCTION sandbox_broker_cancel_own_job(TEXT)
    FROM PUBLIC, sandbox_broker_worker, sandbox_broker_supervisor;
GRANT EXECUTE ON FUNCTION sandbox_broker_cancel_own_job(TEXT)
    TO sandbox_broker_api;
