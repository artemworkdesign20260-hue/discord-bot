BEGIN;

-- Complete the broker execution-to-cleanup lifecycle. This migration belongs
-- only on a separately provisioned broker database, never Grox production.
-- A worker outcome is only a candidate: publication-grade PASSED is written
-- only after the supervisor proves cleanup succeeded.

DO $preflight$
DECLARE
    required_column TEXT;
BEGIN
    IF to_regclass('public.sandbox_broker_jobs') IS NULL THEN
        RAISE EXCEPTION 'sandbox_broker_jobs base table is required';
    END IF;
    SELECT required.column_name INTO required_column
    FROM unnest(ARRAY[
        'job_id', 'state', 'lease_owner', 'lease_token_hash', 'revision',
        'outcome_candidate', 'result_status', 'cleanup_succeeded',
        'worker_isolation_confirmed', 'checks_passed', 'health_check_passed',
        'finished_at', 'cleanup_lease_owner', 'cleanup_lease_token_hash',
        'cleanup_revision', 'cleanup_manual_review_required'
    ]) AS required(column_name)
    WHERE NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_attribute attribute
        WHERE attribute.attrelid = 'public.sandbox_broker_jobs'::regclass
          AND attribute.attname = required.column_name
          AND attribute.attnum > 0 AND NOT attribute.attisdropped
    )
    LIMIT 1;
    IF required_column IS NOT NULL THEN
        RAISE EXCEPTION 'sandbox_broker_jobs is missing lifecycle column: %', required_column;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'sandbox_broker_supervisor'
    ) OR NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'sandbox_broker_cleanup_owner'
    ) THEN
        RAISE EXCEPTION 'broker supervisor and cleanup owner roles are required';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_class relation
        WHERE relation.oid = 'public.sandbox_broker_jobs'::regclass
          AND relation.relrowsecurity
    ) THEN
        RAISE EXCEPTION 'broker jobs RLS requires a separately reviewed lifecycle policy';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_auth_members membership
        JOIN pg_catalog.pg_roles role ON role.oid IN (membership.roleid, membership.member)
        WHERE role.rolname IN ('sandbox_broker_supervisor', 'sandbox_broker_cleanup_owner')
    ) THEN
        RAISE EXCEPTION 'broker supervisor and cleanup owner must not participate in role memberships';
    END IF;
END;
$preflight$;

GRANT sandbox_broker_cleanup_owner TO CURRENT_USER;

CREATE OR REPLACE FUNCTION public.sandbox_broker_record_outcome(
    p_job_id TEXT,
    p_supervisor_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_revision BIGINT,
    p_artifact_sha256 TEXT,
    p_result_status TEXT,
    p_worker_isolation_confirmed BOOLEAN,
    p_checks_passed BOOLEAN,
    p_health_check_passed BOOLEAN
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $record_outcome$
BEGIN
    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(p_supervisor_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 1
       OR COALESCE(p_artifact_sha256, '') !~ '^[0-9a-f]{64}$'
       OR p_result_status IS NULL
       OR p_result_status NOT IN (
           'PASSED', 'FAILED', 'TIMED_OUT', 'UNSUPPORTED_DEPENDENCY', 'INFRA_ERROR'
       )
       OR p_worker_isolation_confirmed IS NULL
       OR p_checks_passed IS NULL
       OR p_health_check_passed IS NULL THEN
        RAISE EXCEPTION 'broker outcome arguments are invalid'
            USING ERRCODE = '22023';
    END IF;
    IF p_result_status = 'PASSED'
       AND NOT (
           p_worker_isolation_confirmed
           AND p_checks_passed
           AND p_health_check_passed
       ) THEN
        RAISE EXCEPTION 'PASSED candidate requires isolation, checks, and health proof'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET state = 'CLEANUP_PENDING',
        outcome_candidate = pg_catalog.jsonb_build_object(
            'status', p_result_status,
            'worker_isolation_confirmed', p_worker_isolation_confirmed,
            'checks_passed', p_checks_passed,
            'health_check_passed', p_health_check_passed,
            'artifact_sha256', p_artifact_sha256
        ),
        lease_owner = NULL,
        lease_token_hash = NULL,
        lease_expires_at = NULL,
        lease_deadline_at = NULL,
        revision = revision + 1,
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND state = 'RUNNING'
      AND lease_owner = p_supervisor_id
      AND lease_token_hash = p_lease_token_hash
      AND revision = p_expected_revision
      AND artifact_sha256 = p_artifact_sha256
      AND lease_expires_at > clock_timestamp()
      AND lease_deadline_at > clock_timestamp();

    RETURN FOUND;
END;
$record_outcome$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_finish_cleanup(
    p_job_id TEXT,
    p_supervisor_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_cleanup_revision BIGINT,
    p_cleanup_succeeded BOOLEAN,
    p_error_code TEXT DEFAULT NULL
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $finish_cleanup$
DECLARE
    candidate JSONB;
    candidate_status TEXT;
    isolation_ok BOOLEAN;
    checks_ok BOOLEAN;
    health_ok BOOLEAN;
BEGIN
    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(p_supervisor_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_cleanup_revision IS NULL OR p_expected_cleanup_revision < 1
       OR p_cleanup_succeeded IS NULL
       OR (p_error_code IS NOT NULL AND p_error_code !~ '^[A-Z][A-Z0-9_]{0,63}$') THEN
        RAISE EXCEPTION 'broker cleanup result arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT outcome_candidate INTO candidate
    FROM public.sandbox_broker_jobs
    WHERE job_id = p_job_id
      AND state = 'CLEANUP_PENDING'
      AND cleanup_lease_owner = p_supervisor_id
      AND cleanup_lease_token_hash = p_lease_token_hash
      AND cleanup_revision = p_expected_cleanup_revision
      AND cleanup_lease_expires_at > clock_timestamp()
      AND cleanup_lease_deadline_at > clock_timestamp()
    FOR UPDATE;

    IF NOT FOUND OR candidate IS NULL
       OR pg_catalog.jsonb_typeof(candidate) <> 'object' THEN
        RETURN FALSE;
    END IF;

    candidate_status := candidate ->> 'status';
    isolation_ok := candidate -> 'worker_isolation_confirmed' = 'true'::jsonb;
    checks_ok := candidate -> 'checks_passed' = 'true'::jsonb;
    health_ok := candidate -> 'health_check_passed' = 'true'::jsonb;

    IF candidate_status IS NULL OR candidate_status NOT IN (
        'PASSED', 'FAILED', 'TIMED_OUT', 'UNSUPPORTED_DEPENDENCY', 'INFRA_ERROR'
    ) OR (candidate -> 'worker_isolation_confirmed' IS DISTINCT FROM 'true'::jsonb
          AND candidate -> 'worker_isolation_confirmed' IS DISTINCT FROM 'false'::jsonb)
      OR (candidate -> 'checks_passed' IS DISTINCT FROM 'true'::jsonb
          AND candidate -> 'checks_passed' IS DISTINCT FROM 'false'::jsonb)
      OR (candidate -> 'health_check_passed' IS DISTINCT FROM 'true'::jsonb
          AND candidate -> 'health_check_passed' IS DISTINCT FROM 'false'::jsonb)
      OR candidate ->> 'artifact_sha256' IS NULL
      OR candidate ->> 'artifact_sha256' !~ '^[0-9a-f]{64}
        RAISE EXCEPTION 'stored broker outcome candidate is malformed';
    END IF;

    IF p_cleanup_succeeded THEN
        UPDATE public.sandbox_broker_jobs
        SET state = candidate_status,
            result_status = candidate_status,
            cleanup_succeeded = TRUE,
            worker_isolation_confirmed = isolation_ok,
            checks_passed = checks_ok,
            health_check_passed = health_ok,
            finished_at = clock_timestamp(),
            cleanup_lease_owner = NULL,
            cleanup_lease_token_hash = NULL,
            cleanup_lease_expires_at = NULL,
            cleanup_lease_deadline_at = NULL,
            cleanup_revision = cleanup_revision + 1,
            cleanup_last_error_code = NULL,
            updated_at = clock_timestamp()
        WHERE job_id = p_job_id;
    ELSE
        -- A failed destroy is not a terminal QA result and must be quarantined.
        -- Preserve the candidate for operator reconciliation; never mark PASSED.
        UPDATE public.sandbox_broker_jobs
        SET state = 'NEEDS_RECONCILIATION',
            cleanup_succeeded = FALSE,
            worker_isolation_confirmed = isolation_ok,
            checks_passed = checks_ok,
            health_check_passed = health_ok,
            cleanup_manual_review_required = TRUE,
            cleanup_lease_owner = NULL,
            cleanup_lease_token_hash = NULL,
            cleanup_lease_expires_at = NULL,
            cleanup_lease_deadline_at = NULL,
            cleanup_revision = cleanup_revision + 1,
            cleanup_last_error_code = COALESCE(p_error_code, 'CLEANUP_UNCONFIRMED'),
            last_error_code = COALESCE(p_error_code, 'CLEANUP_UNCONFIRMED'),
            updated_at = clock_timestamp()
        WHERE job_id = p_job_id;
    END IF;
    RETURN TRUE;
END;
$finish_cleanup$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_cleanup_owner;
ALTER FUNCTION public.sandbox_broker_record_outcome(
    TEXT, TEXT, TEXT, BIGINT, TEXT, TEXT, BOOLEAN, BOOLEAN, BOOLEAN
) OWNER TO sandbox_broker_cleanup_owner;
ALTER FUNCTION public.sandbox_broker_finish_cleanup(
    TEXT, TEXT, TEXT, BIGINT, BOOLEAN, TEXT
) OWNER TO sandbox_broker_cleanup_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_cleanup_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_record_outcome(
    TEXT, TEXT, TEXT, BIGINT, TEXT, TEXT, BOOLEAN, BOOLEAN, BOOLEAN
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_record_outcome(
    TEXT, TEXT, TEXT, BIGINT, TEXT, TEXT, BOOLEAN, BOOLEAN, BOOLEAN
) TO sandbox_broker_supervisor;

REVOKE ALL ON FUNCTION public.sandbox_broker_finish_cleanup(
    TEXT, TEXT, TEXT, BIGINT, BOOLEAN, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_finish_cleanup(
    TEXT, TEXT, TEXT, BIGINT, BOOLEAN, TEXT
) TO sandbox_broker_supervisor;

REVOKE sandbox_broker_cleanup_owner FROM CURRENT_USER;
COMMIT;

       OR p_result_status IS NULL
       OR p_result_status NOT IN (
           'PASSED', 'FAILED', 'TIMED_OUT', 'UNSUPPORTED_DEPENDENCY', 'INFRA_ERROR'
       )
       OR p_worker_isolation_confirmed IS NULL
       OR p_checks_passed IS NULL
       OR p_health_check_passed IS NULL THEN
        RAISE EXCEPTION 'broker outcome arguments are invalid'
            USING ERRCODE = '22023';
    END IF;
    IF p_result_status = 'PASSED'
       AND NOT (
           p_worker_isolation_confirmed
           AND p_checks_passed
           AND p_health_check_passed
       ) THEN
        RAISE EXCEPTION 'PASSED candidate requires isolation, checks, and health proof'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET state = 'CLEANUP_PENDING',
        outcome_candidate = pg_catalog.jsonb_build_object(
            'status', p_result_status,
            'worker_isolation_confirmed', p_worker_isolation_confirmed,
            'checks_passed', p_checks_passed,
            'health_check_passed', p_health_check_passed
        ),
        lease_owner = NULL,
        lease_token_hash = NULL,
        lease_expires_at = NULL,
        lease_deadline_at = NULL,
        revision = revision + 1,
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND state = 'RUNNING'
      AND lease_owner = p_supervisor_id
      AND lease_token_hash = p_lease_token_hash
      AND revision = p_expected_revision
      AND lease_expires_at > clock_timestamp()
      AND lease_deadline_at > clock_timestamp();

    RETURN FOUND;
END;
$record_outcome$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_finish_cleanup(
    p_job_id TEXT,
    p_supervisor_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_cleanup_revision BIGINT,
    p_cleanup_succeeded BOOLEAN,
    p_error_code TEXT DEFAULT NULL
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $finish_cleanup$
DECLARE
    candidate JSONB;
    candidate_status TEXT;
    isolation_ok BOOLEAN;
    checks_ok BOOLEAN;
    health_ok BOOLEAN;
BEGIN
    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(p_supervisor_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_cleanup_revision IS NULL OR p_expected_cleanup_revision < 1
       OR p_cleanup_succeeded IS NULL
       OR (p_error_code IS NOT NULL AND p_error_code !~ '^[A-Z][A-Z0-9_]{0,63}$') THEN
        RAISE EXCEPTION 'broker cleanup result arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT outcome_candidate INTO candidate
    FROM public.sandbox_broker_jobs
    WHERE job_id = p_job_id
      AND state = 'CLEANUP_PENDING'
      AND cleanup_lease_owner = p_supervisor_id
      AND cleanup_lease_token_hash = p_lease_token_hash
      AND cleanup_revision = p_expected_cleanup_revision
      AND cleanup_lease_expires_at > clock_timestamp()
      AND cleanup_lease_deadline_at > clock_timestamp()
    FOR UPDATE;

    IF NOT FOUND OR candidate IS NULL
       OR pg_catalog.jsonb_typeof(candidate) <> 'object' THEN
        RETURN FALSE;
    END IF;

    candidate_status := candidate ->> 'status';
    isolation_ok := candidate -> 'worker_isolation_confirmed' = 'true'::jsonb;
    checks_ok := candidate -> 'checks_passed' = 'true'::jsonb;
    health_ok := candidate -> 'health_check_passed' = 'true'::jsonb;

    IF candidate_status NOT IN (
        'PASSED', 'FAILED', 'TIMED_OUT', 'UNSUPPORTED_DEPENDENCY', 'INFRA_ERROR'
    ) OR candidate -> 'worker_isolation_confirmed' NOT IN ('true'::jsonb, 'false'::jsonb)
      OR candidate -> 'checks_passed' NOT IN ('true'::jsonb, 'false'::jsonb)
      OR candidate -> 'health_check_passed' NOT IN ('true'::jsonb, 'false'::jsonb) THEN
        RAISE EXCEPTION 'stored broker outcome candidate is malformed';
    END IF;

    IF p_cleanup_succeeded THEN
        UPDATE public.sandbox_broker_jobs
        SET state = candidate_status,
            result_status = candidate_status,
            cleanup_succeeded = TRUE,
            worker_isolation_confirmed = isolation_ok,
            checks_passed = checks_ok,
            health_check_passed = health_ok,
            finished_at = clock_timestamp(),
            cleanup_lease_owner = NULL,
            cleanup_lease_token_hash = NULL,
            cleanup_lease_expires_at = NULL,
            cleanup_lease_deadline_at = NULL,
            cleanup_revision = cleanup_revision + 1,
            cleanup_last_error_code = NULL,
            updated_at = clock_timestamp()
        WHERE job_id = p_job_id;
    ELSE
        -- A failed destroy is not a terminal QA result and must be quarantined.
        -- Preserve the candidate for operator reconciliation; never mark PASSED.
        UPDATE public.sandbox_broker_jobs
        SET state = 'NEEDS_RECONCILIATION',
            cleanup_succeeded = FALSE,
            worker_isolation_confirmed = isolation_ok,
            checks_passed = checks_ok,
            health_check_passed = health_ok,
            cleanup_manual_review_required = TRUE,
            cleanup_lease_owner = NULL,
            cleanup_lease_token_hash = NULL,
            cleanup_lease_expires_at = NULL,
            cleanup_lease_deadline_at = NULL,
            cleanup_revision = cleanup_revision + 1,
            cleanup_last_error_code = COALESCE(p_error_code, 'CLEANUP_UNCONFIRMED'),
            last_error_code = COALESCE(p_error_code, 'CLEANUP_UNCONFIRMED'),
            updated_at = clock_timestamp()
        WHERE job_id = p_job_id;
    END IF;
    RETURN TRUE;
END;
$finish_cleanup$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_cleanup_owner;
ALTER FUNCTION public.sandbox_broker_record_outcome(
    TEXT, TEXT, TEXT, BIGINT, TEXT, BOOLEAN, BOOLEAN, BOOLEAN
) OWNER TO sandbox_broker_cleanup_owner;
ALTER FUNCTION public.sandbox_broker_finish_cleanup(
    TEXT, TEXT, TEXT, BIGINT, BOOLEAN, TEXT
) OWNER TO sandbox_broker_cleanup_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_cleanup_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_record_outcome(
    TEXT, TEXT, TEXT, BIGINT, TEXT, BOOLEAN, BOOLEAN, BOOLEAN
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_record_outcome(
    TEXT, TEXT, TEXT, BIGINT, TEXT, BOOLEAN, BOOLEAN, BOOLEAN
) TO sandbox_broker_supervisor;

REVOKE ALL ON FUNCTION public.sandbox_broker_finish_cleanup(
    TEXT, TEXT, TEXT, BIGINT, BOOLEAN, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_finish_cleanup(
    TEXT, TEXT, TEXT, BIGINT, BOOLEAN, TEXT
) TO sandbox_broker_supervisor;

REVOKE sandbox_broker_cleanup_owner FROM CURRENT_USER;
COMMIT;
 THEN
        RAISE EXCEPTION 'stored broker outcome candidate is malformed';
    END IF;

    IF p_cleanup_succeeded THEN
        UPDATE public.sandbox_broker_jobs
        SET state = candidate_status,
            result_status = candidate_status,
            cleanup_succeeded = TRUE,
            worker_isolation_confirmed = isolation_ok,
            checks_passed = checks_ok,
            health_check_passed = health_ok,
            finished_at = clock_timestamp(),
            cleanup_lease_owner = NULL,
            cleanup_lease_token_hash = NULL,
            cleanup_lease_expires_at = NULL,
            cleanup_lease_deadline_at = NULL,
            cleanup_revision = cleanup_revision + 1,
            cleanup_last_error_code = NULL,
            updated_at = clock_timestamp()
        WHERE job_id = p_job_id;
    ELSE
        -- A failed destroy is not a terminal QA result and must be quarantined.
        -- Preserve the candidate for operator reconciliation; never mark PASSED.
        UPDATE public.sandbox_broker_jobs
        SET state = 'NEEDS_RECONCILIATION',
            cleanup_succeeded = FALSE,
            worker_isolation_confirmed = isolation_ok,
            checks_passed = checks_ok,
            health_check_passed = health_ok,
            cleanup_manual_review_required = TRUE,
            cleanup_lease_owner = NULL,
            cleanup_lease_token_hash = NULL,
            cleanup_lease_expires_at = NULL,
            cleanup_lease_deadline_at = NULL,
            cleanup_revision = cleanup_revision + 1,
            cleanup_last_error_code = COALESCE(p_error_code, 'CLEANUP_UNCONFIRMED'),
            last_error_code = COALESCE(p_error_code, 'CLEANUP_UNCONFIRMED'),
            updated_at = clock_timestamp()
        WHERE job_id = p_job_id;
    END IF;
    RETURN TRUE;
END;
$finish_cleanup$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_cleanup_owner;
ALTER FUNCTION public.sandbox_broker_record_outcome(
    TEXT, TEXT, TEXT, BIGINT, TEXT, TEXT, BOOLEAN, BOOLEAN, BOOLEAN
) OWNER TO sandbox_broker_cleanup_owner;
ALTER FUNCTION public.sandbox_broker_finish_cleanup(
    TEXT, TEXT, TEXT, BIGINT, BOOLEAN, TEXT
) OWNER TO sandbox_broker_cleanup_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_cleanup_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_record_outcome(
    TEXT, TEXT, TEXT, BIGINT, TEXT, TEXT, BOOLEAN, BOOLEAN, BOOLEAN
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_record_outcome(
    TEXT, TEXT, TEXT, BIGINT, TEXT, TEXT, BOOLEAN, BOOLEAN, BOOLEAN
) TO sandbox_broker_supervisor;

REVOKE ALL ON FUNCTION public.sandbox_broker_finish_cleanup(
    TEXT, TEXT, TEXT, BIGINT, BOOLEAN, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_finish_cleanup(
    TEXT, TEXT, TEXT, BIGINT, BOOLEAN, TEXT
) TO sandbox_broker_supervisor;

REVOKE sandbox_broker_cleanup_owner FROM CURRENT_USER;
COMMIT;

       OR p_result_status IS NULL
       OR p_result_status NOT IN (
           'PASSED', 'FAILED', 'TIMED_OUT', 'UNSUPPORTED_DEPENDENCY', 'INFRA_ERROR'
       )
       OR p_worker_isolation_confirmed IS NULL
       OR p_checks_passed IS NULL
       OR p_health_check_passed IS NULL THEN
        RAISE EXCEPTION 'broker outcome arguments are invalid'
            USING ERRCODE = '22023';
    END IF;
    IF p_result_status = 'PASSED'
       AND NOT (
           p_worker_isolation_confirmed
           AND p_checks_passed
           AND p_health_check_passed
       ) THEN
        RAISE EXCEPTION 'PASSED candidate requires isolation, checks, and health proof'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET state = 'CLEANUP_PENDING',
        outcome_candidate = pg_catalog.jsonb_build_object(
            'status', p_result_status,
            'worker_isolation_confirmed', p_worker_isolation_confirmed,
            'checks_passed', p_checks_passed,
            'health_check_passed', p_health_check_passed
        ),
        lease_owner = NULL,
        lease_token_hash = NULL,
        lease_expires_at = NULL,
        lease_deadline_at = NULL,
        revision = revision + 1,
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND state = 'RUNNING'
      AND lease_owner = p_supervisor_id
      AND lease_token_hash = p_lease_token_hash
      AND revision = p_expected_revision
      AND lease_expires_at > clock_timestamp()
      AND lease_deadline_at > clock_timestamp();

    RETURN FOUND;
END;
$record_outcome$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_finish_cleanup(
    p_job_id TEXT,
    p_supervisor_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_cleanup_revision BIGINT,
    p_cleanup_succeeded BOOLEAN,
    p_error_code TEXT DEFAULT NULL
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $finish_cleanup$
DECLARE
    candidate JSONB;
    candidate_status TEXT;
    isolation_ok BOOLEAN;
    checks_ok BOOLEAN;
    health_ok BOOLEAN;
BEGIN
    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(p_supervisor_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_cleanup_revision IS NULL OR p_expected_cleanup_revision < 1
       OR p_cleanup_succeeded IS NULL
       OR (p_error_code IS NOT NULL AND p_error_code !~ '^[A-Z][A-Z0-9_]{0,63}$') THEN
        RAISE EXCEPTION 'broker cleanup result arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT outcome_candidate INTO candidate
    FROM public.sandbox_broker_jobs
    WHERE job_id = p_job_id
      AND state = 'CLEANUP_PENDING'
      AND cleanup_lease_owner = p_supervisor_id
      AND cleanup_lease_token_hash = p_lease_token_hash
      AND cleanup_revision = p_expected_cleanup_revision
      AND cleanup_lease_expires_at > clock_timestamp()
      AND cleanup_lease_deadline_at > clock_timestamp()
    FOR UPDATE;

    IF NOT FOUND OR candidate IS NULL
       OR pg_catalog.jsonb_typeof(candidate) <> 'object' THEN
        RETURN FALSE;
    END IF;

    candidate_status := candidate ->> 'status';
    isolation_ok := candidate -> 'worker_isolation_confirmed' = 'true'::jsonb;
    checks_ok := candidate -> 'checks_passed' = 'true'::jsonb;
    health_ok := candidate -> 'health_check_passed' = 'true'::jsonb;

    IF candidate_status NOT IN (
        'PASSED', 'FAILED', 'TIMED_OUT', 'UNSUPPORTED_DEPENDENCY', 'INFRA_ERROR'
    ) OR candidate -> 'worker_isolation_confirmed' NOT IN ('true'::jsonb, 'false'::jsonb)
      OR candidate -> 'checks_passed' NOT IN ('true'::jsonb, 'false'::jsonb)
      OR candidate -> 'health_check_passed' NOT IN ('true'::jsonb, 'false'::jsonb) THEN
        RAISE EXCEPTION 'stored broker outcome candidate is malformed';
    END IF;

    IF p_cleanup_succeeded THEN
        UPDATE public.sandbox_broker_jobs
        SET state = candidate_status,
            result_status = candidate_status,
            cleanup_succeeded = TRUE,
            worker_isolation_confirmed = isolation_ok,
            checks_passed = checks_ok,
            health_check_passed = health_ok,
            finished_at = clock_timestamp(),
            cleanup_lease_owner = NULL,
            cleanup_lease_token_hash = NULL,
            cleanup_lease_expires_at = NULL,
            cleanup_lease_deadline_at = NULL,
            cleanup_revision = cleanup_revision + 1,
            cleanup_last_error_code = NULL,
            updated_at = clock_timestamp()
        WHERE job_id = p_job_id;
    ELSE
        -- A failed destroy is not a terminal QA result and must be quarantined.
        -- Preserve the candidate for operator reconciliation; never mark PASSED.
        UPDATE public.sandbox_broker_jobs
        SET state = 'NEEDS_RECONCILIATION',
            cleanup_succeeded = FALSE,
            worker_isolation_confirmed = isolation_ok,
            checks_passed = checks_ok,
            health_check_passed = health_ok,
            cleanup_manual_review_required = TRUE,
            cleanup_lease_owner = NULL,
            cleanup_lease_token_hash = NULL,
            cleanup_lease_expires_at = NULL,
            cleanup_lease_deadline_at = NULL,
            cleanup_revision = cleanup_revision + 1,
            cleanup_last_error_code = COALESCE(p_error_code, 'CLEANUP_UNCONFIRMED'),
            last_error_code = COALESCE(p_error_code, 'CLEANUP_UNCONFIRMED'),
            updated_at = clock_timestamp()
        WHERE job_id = p_job_id;
    END IF;
    RETURN TRUE;
END;
$finish_cleanup$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_cleanup_owner;
ALTER FUNCTION public.sandbox_broker_record_outcome(
    TEXT, TEXT, TEXT, BIGINT, TEXT, BOOLEAN, BOOLEAN, BOOLEAN
) OWNER TO sandbox_broker_cleanup_owner;
ALTER FUNCTION public.sandbox_broker_finish_cleanup(
    TEXT, TEXT, TEXT, BIGINT, BOOLEAN, TEXT
) OWNER TO sandbox_broker_cleanup_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_cleanup_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_record_outcome(
    TEXT, TEXT, TEXT, BIGINT, TEXT, BOOLEAN, BOOLEAN, BOOLEAN
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_record_outcome(
    TEXT, TEXT, TEXT, BIGINT, TEXT, BOOLEAN, BOOLEAN, BOOLEAN
) TO sandbox_broker_supervisor;

REVOKE ALL ON FUNCTION public.sandbox_broker_finish_cleanup(
    TEXT, TEXT, TEXT, BIGINT, BOOLEAN, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_finish_cleanup(
    TEXT, TEXT, TEXT, BIGINT, BOOLEAN, TEXT
) TO sandbox_broker_supervisor;

REVOKE sandbox_broker_cleanup_owner FROM CURRENT_USER;
COMMIT;
