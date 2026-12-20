-- Read-only supervisor queue for jobs awaiting independent cleanup.
-- Apply after the worker-read validation migration.
-- This does not finalize jobs, release quota, or claim that provider cleanup
-- has happened. Provider evidence and finalization are separate future steps.

CREATE OR REPLACE FUNCTION sandbox_broker_list_cleanup_pending(p_limit INTEGER DEFAULT 50)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $cleanup_queue$
DECLARE
    cleanup_jobs JSONB;
BEGIN
    IF p_limit IS NULL OR p_limit < 1 OR p_limit > 100 THEN
        RAISE EXCEPTION 'cleanup queue limit must be between 1 and 100'
            USING ERRCODE = '22023';
    END IF;

    SELECT COALESCE(
        jsonb_agg(
            jsonb_build_object(
                'job_id', q.job_id,
                'tenant_id', q.tenant_id,
                'outcome_candidate', q.outcome_candidate,
                'revision', q.revision,
                'updated_at', q.updated_at
            )
            ORDER BY q.updated_at ASC, q.job_id ASC
        ),
        '[]'::JSONB
    )
    INTO cleanup_jobs
    FROM (
        SELECT job_id, tenant_id, outcome_candidate, revision, updated_at
        FROM public.sandbox_broker_jobs
        WHERE state = 'CLEANUP_PENDING'
        ORDER BY updated_at ASC, job_id ASC
        LIMIT p_limit
    ) AS q;

    RETURN cleanup_jobs;
END;
$cleanup_queue$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_api_owner;
ALTER FUNCTION sandbox_broker_list_cleanup_pending(INTEGER)
    OWNER TO sandbox_broker_api_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_api_owner;

REVOKE ALL ON FUNCTION sandbox_broker_list_cleanup_pending(INTEGER)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker;
GRANT EXECUTE ON FUNCTION sandbox_broker_list_cleanup_pending(INTEGER)
    TO sandbox_broker_supervisor;
