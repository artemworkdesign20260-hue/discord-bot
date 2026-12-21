-- Freeze the worker's cleanup outcome candidate after handoff.
-- A trusted finalizer may clear it while atomically moving the job out of
-- CLEANUP_PENDING; it may never replace it with a different non-null value.

CREATE OR REPLACE FUNCTION public.sandbox_broker_guard_cleanup_candidate_immutable()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $guard_cleanup_candidate$
BEGIN
    IF OLD.state = 'CLEANUP_PENDING'
       AND NEW.outcome_candidate IS DISTINCT FROM OLD.outcome_candidate
       AND NEW.outcome_candidate IS NOT NULL THEN
        RAISE EXCEPTION 'cleanup outcome candidate is immutable after handoff'
            USING ERRCODE = '55000';
    END IF;

    RETURN NEW;
END;
$guard_cleanup_candidate$;

REVOKE ALL ON FUNCTION
    public.sandbox_broker_guard_cleanup_candidate_immutable()
    FROM PUBLIC;

DROP TRIGGER IF EXISTS sandbox_broker_cleanup_candidate_immutable
    ON public.sandbox_broker_jobs;

CREATE TRIGGER sandbox_broker_cleanup_candidate_immutable
    BEFORE UPDATE OF outcome_candidate ON public.sandbox_broker_jobs
    FOR EACH ROW
    EXECUTE FUNCTION public.sandbox_broker_guard_cleanup_candidate_immutable();
