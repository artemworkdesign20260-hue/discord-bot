-- Defense-in-depth validation for the tenant-bound worker read API.
-- Apply after 20261220c_sandbox_broker_tenant_cancel.sql.
-- The Python client validates IDs too; the database boundary must reject
-- malformed identifiers independently of its callers.

CREATE OR REPLACE FUNCTION sandbox_broker_get_own_job(p_job_id TEXT)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $tenant_read$
DECLARE
    bound_tenant TEXT;
    job_record JSONB;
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

    SELECT j.record INTO job_record
    FROM public.sandbox_broker_jobs AS j
    WHERE j.tenant_id = bound_tenant AND j.job_id = p_job_id;

    RETURN job_record;
END;
$tenant_read$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_api_owner;
ALTER FUNCTION sandbox_broker_get_own_job(TEXT)
    OWNER TO sandbox_broker_api_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_api_owner;

REVOKE ALL ON FUNCTION sandbox_broker_get_own_job(TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_supervisor;
GRANT EXECUTE ON FUNCTION sandbox_broker_get_own_job(TEXT)
    TO sandbox_broker_worker;
