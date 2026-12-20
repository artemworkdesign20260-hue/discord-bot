-- Durable supervisor cleanup claims. Apply only to the dedicated broker DB.
-- This migration does not call providers, finalize jobs, or release quota.

DO $roles$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'sandbox_broker_cleanup_owner'
    ) THEN
        CREATE ROLE sandbox_broker_cleanup_owner NOLOGIN;
    END IF;
END;
$roles$;

ALTER ROLE sandbox_broker_cleanup_owner
    NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;

ALTER TABLE public.sandbox_broker_jobs
    ADD COLUMN IF NOT EXISTS cleanup_attempt_count INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS cleanup_next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    ADD COLUMN IF NOT EXISTS cleanup_lease_owner TEXT,
    ADD COLUMN IF NOT EXISTS cleanup_lease_token_hash CHAR(64),
    ADD COLUMN IF NOT EXISTS cleanup_lease_expires_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS cleanup_lease_deadline_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS cleanup_revision BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS cleanup_last_attempt_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS cleanup_last_error_code TEXT,
    ADD COLUMN IF NOT EXISTS cleanup_attempt_limit INTEGER NOT NULL DEFAULT 10,
    ADD COLUMN IF NOT EXISTS cleanup_manual_review_required BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE public.sandbox_broker_jobs
    DROP CONSTRAINT IF EXISTS sandbox_broker_jobs_cleanup_attempt_count_check;
ALTER TABLE public.sandbox_broker_jobs
    ADD CONSTRAINT sandbox_broker_jobs_cleanup_attempt_count_check
    CHECK (cleanup_attempt_count >= 0);

ALTER TABLE public.sandbox_broker_jobs
    DROP CONSTRAINT IF EXISTS sandbox_broker_jobs_cleanup_attempt_limit_check;
ALTER TABLE public.sandbox_broker_jobs
    ADD CONSTRAINT sandbox_broker_jobs_cleanup_attempt_limit_check
    CHECK (cleanup_attempt_limit BETWEEN 1 AND 50);

ALTER TABLE public.sandbox_broker_jobs
    DROP CONSTRAINT IF EXISTS sandbox_broker_jobs_cleanup_revision_check;
ALTER TABLE public.sandbox_broker_jobs
    ADD CONSTRAINT sandbox_broker_jobs_cleanup_revision_check
    CHECK (cleanup_revision >= 0);

UPDATE public.sandbox_broker_jobs
SET cleanup_lease_deadline_at = cleanup_lease_expires_at
WHERE cleanup_lease_owner IS NOT NULL
  AND cleanup_lease_deadline_at IS NULL;

ALTER TABLE public.sandbox_broker_jobs
    DROP CONSTRAINT IF EXISTS sandbox_broker_jobs_cleanup_lease_shape_check;
ALTER TABLE public.sandbox_broker_jobs
    ADD CONSTRAINT sandbox_broker_jobs_cleanup_lease_shape_check CHECK (
        (cleanup_lease_owner IS NULL
         AND cleanup_lease_token_hash IS NULL
         AND cleanup_lease_expires_at IS NULL
         AND cleanup_lease_deadline_at IS NULL)
        OR
        (cleanup_lease_owner IS NOT NULL
         AND cleanup_lease_owner ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
         AND cleanup_lease_token_hash IS NOT NULL
         AND cleanup_lease_token_hash ~ '^[0-9a-f]{64}$'
         AND cleanup_lease_expires_at IS NOT NULL
         AND cleanup_lease_deadline_at IS NOT NULL
         AND cleanup_lease_deadline_at >= cleanup_lease_expires_at)
    );

CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_cleanup_due_idx
    ON public.sandbox_broker_jobs (
        cleanup_next_attempt_at, cleanup_lease_expires_at, job_id
    )
    WHERE state = 'CLEANUP_PENDING';

-- The NOLOGIN owner can update the broker table only from this narrowly scoped
-- SECURITY DEFINER function. No service login is granted membership in it.
GRANT USAGE ON SCHEMA public TO sandbox_broker_cleanup_owner;
GRANT SELECT, UPDATE ON public.sandbox_broker_jobs
    TO sandbox_broker_cleanup_owner;

CREATE OR REPLACE FUNCTION public.sandbox_broker_claim_cleanup(
    p_supervisor_id TEXT,
    p_lease_token_hash TEXT,
    p_lease_seconds INTEGER DEFAULT 60
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $claim_cleanup$
DECLARE
    selected_job RECORD;
    claimed JSONB;
BEGIN
    IF COALESCE(p_supervisor_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_lease_seconds IS NULL
       OR p_lease_seconds NOT BETWEEN 10 AND 300 THEN
        RAISE EXCEPTION 'cleanup claim arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    -- If the supervisor crashed during the final permitted attempt,
    -- quarantine the job once its lease expires instead of leaving it
    -- silently ineligible for another claim.
    UPDATE public.sandbox_broker_jobs
    SET cleanup_manual_review_required = TRUE,
        cleanup_lease_owner = NULL,
        cleanup_lease_token_hash = NULL,
        cleanup_lease_expires_at = NULL,
        cleanup_lease_deadline_at = NULL,
        cleanup_last_error_code = COALESCE(
            cleanup_last_error_code, 'ATTEMPTS_EXHAUSTED'
        ),
        cleanup_revision = cleanup_revision + 1,
        updated_at = now()
    WHERE state = 'CLEANUP_PENDING'
      AND cleanup_attempt_count >= cleanup_attempt_limit
      AND cleanup_manual_review_required = FALSE
      AND (
          cleanup_lease_expires_at IS NULL
          OR cleanup_lease_expires_at <= now()
      );

    SELECT job_id
    INTO selected_job
    FROM public.sandbox_broker_jobs
    WHERE state = 'CLEANUP_PENDING'
      AND cleanup_next_attempt_at <= now()
      AND cleanup_manual_review_required = FALSE
      AND cleanup_attempt_count < cleanup_attempt_limit
      AND (
          cleanup_lease_expires_at IS NULL
          OR cleanup_lease_expires_at <= now()
      )
    ORDER BY cleanup_next_attempt_at ASC, job_id ASC
    LIMIT 1
    FOR UPDATE SKIP LOCKED;

    IF NOT FOUND THEN
        RETURN NULL;
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET cleanup_attempt_count = cleanup_attempt_count + 1,
        cleanup_lease_owner = p_supervisor_id,
        cleanup_lease_token_hash = p_lease_token_hash,
        cleanup_lease_expires_at = now() + make_interval(secs => p_lease_seconds),
        cleanup_lease_deadline_at = now() + interval '10 minutes',
        cleanup_last_attempt_at = now(),
        cleanup_revision = cleanup_revision + 1,
        updated_at = now()
    WHERE job_id = selected_job.job_id
      AND state = 'CLEANUP_PENDING'
    RETURNING jsonb_build_object(
        'job_id', job_id,
        'tenant_id', tenant_id,
        'outcome_candidate', outcome_candidate,
        'revision', revision,
        'cleanup_attempt_count', cleanup_attempt_count,
        'cleanup_revision', cleanup_revision,
        'cleanup_lease_expires_at', cleanup_lease_expires_at,
        'cleanup_lease_deadline_at', cleanup_lease_deadline_at
    )
    INTO claimed;

    RETURN claimed;
END;
$claim_cleanup$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_cleanup_owner;
ALTER FUNCTION public.sandbox_broker_claim_cleanup(TEXT, TEXT, INTEGER)
    OWNER TO sandbox_broker_cleanup_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_cleanup_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_claim_cleanup(TEXT, TEXT, INTEGER)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_claim_cleanup(TEXT, TEXT, INTEGER)
    TO sandbox_broker_supervisor;


-- Extend only the caller's live cleanup lease, never beyond its fixed
-- per-attempt deadline. Heartbeats do not change the fencing revision.
CREATE OR REPLACE FUNCTION public.sandbox_broker_heartbeat_cleanup(
    p_job_id TEXT,
    p_supervisor_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_cleanup_revision BIGINT,
    p_lease_seconds INTEGER DEFAULT 60
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $heartbeat_cleanup$
BEGIN
    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}
-- one-time token and current cleanup revision. This schedules another attempt;
-- it does not mark the provider resource absent or release tenant quota.
CREATE OR REPLACE FUNCTION public.sandbox_broker_schedule_cleanup_retry(
    p_job_id TEXT,
    p_supervisor_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_cleanup_revision BIGINT,
    p_retry_at TIMESTAMPTZ,
    p_error_code TEXT
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $schedule_cleanup_retry$
BEGIN
    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_supervisor_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_cleanup_revision IS NULL
       OR p_expected_cleanup_revision < 1
       OR p_retry_at IS NULL
       OR p_retry_at <= now()
       OR p_retry_at > now() + interval '15 minutes'
       OR COALESCE(p_error_code, '') !~ '^[A-Z][A-Z0-9_]{0,63}$' THEN
        RAISE EXCEPTION 'cleanup retry arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET cleanup_next_attempt_at = p_retry_at,
        cleanup_manual_review_required =
            (cleanup_attempt_count >= cleanup_attempt_limit),
        cleanup_lease_owner = NULL,
        cleanup_lease_token_hash = NULL,
        cleanup_lease_expires_at = NULL,
        cleanup_lease_deadline_at = NULL,
        cleanup_last_error_code = p_error_code,
        cleanup_revision = cleanup_revision + 1,
        updated_at = now()
    WHERE job_id = p_job_id
      AND state = 'CLEANUP_PENDING'
      AND cleanup_lease_owner = p_supervisor_id
      AND cleanup_lease_token_hash = p_lease_token_hash
      AND cleanup_revision = p_expected_cleanup_revision
      AND cleanup_lease_expires_at > now();

    RETURN FOUND;
END;
$schedule_cleanup_retry$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_cleanup_owner;
ALTER FUNCTION public.sandbox_broker_schedule_cleanup_retry(
    TEXT, TEXT, TEXT, BIGINT, TIMESTAMPTZ, TEXT
) OWNER TO sandbox_broker_cleanup_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_cleanup_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_schedule_cleanup_retry(
    TEXT, TEXT, TEXT, BIGINT, TIMESTAMPTZ, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_schedule_cleanup_retry(
    TEXT, TEXT, TEXT, BIGINT, TIMESTAMPTZ, TEXT
) TO sandbox_broker_supervisor;

       OR COALESCE(p_supervisor_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}
-- one-time token and current cleanup revision. This schedules another attempt;
-- it does not mark the provider resource absent or release tenant quota.
CREATE OR REPLACE FUNCTION public.sandbox_broker_schedule_cleanup_retry(
    p_job_id TEXT,
    p_supervisor_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_cleanup_revision BIGINT,
    p_retry_at TIMESTAMPTZ,
    p_error_code TEXT
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $schedule_cleanup_retry$
BEGIN
    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_supervisor_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_cleanup_revision IS NULL
       OR p_expected_cleanup_revision < 1
       OR p_retry_at IS NULL
       OR p_retry_at <= now()
       OR p_retry_at > now() + interval '15 minutes'
       OR COALESCE(p_error_code, '') !~ '^[A-Z][A-Z0-9_]{0,63}$' THEN
        RAISE EXCEPTION 'cleanup retry arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET cleanup_next_attempt_at = p_retry_at,
        cleanup_manual_review_required =
            (cleanup_attempt_count >= cleanup_attempt_limit),
        cleanup_lease_owner = NULL,
        cleanup_lease_token_hash = NULL,
        cleanup_lease_expires_at = NULL,
        cleanup_lease_deadline_at = NULL,
        cleanup_last_error_code = p_error_code,
        cleanup_revision = cleanup_revision + 1,
        updated_at = now()
    WHERE job_id = p_job_id
      AND state = 'CLEANUP_PENDING'
      AND cleanup_lease_owner = p_supervisor_id
      AND cleanup_lease_token_hash = p_lease_token_hash
      AND cleanup_revision = p_expected_cleanup_revision
      AND cleanup_lease_expires_at > now();

    RETURN FOUND;
END;
$schedule_cleanup_retry$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_cleanup_owner;
ALTER FUNCTION public.sandbox_broker_schedule_cleanup_retry(
    TEXT, TEXT, TEXT, BIGINT, TIMESTAMPTZ, TEXT
) OWNER TO sandbox_broker_cleanup_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_cleanup_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_schedule_cleanup_retry(
    TEXT, TEXT, TEXT, BIGINT, TIMESTAMPTZ, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_schedule_cleanup_retry(
    TEXT, TEXT, TEXT, BIGINT, TIMESTAMPTZ, TEXT
) TO sandbox_broker_supervisor;

       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}
-- one-time token and current cleanup revision. This schedules another attempt;
-- it does not mark the provider resource absent or release tenant quota.
CREATE OR REPLACE FUNCTION public.sandbox_broker_schedule_cleanup_retry(
    p_job_id TEXT,
    p_supervisor_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_cleanup_revision BIGINT,
    p_retry_at TIMESTAMPTZ,
    p_error_code TEXT
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $schedule_cleanup_retry$
BEGIN
    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_supervisor_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_cleanup_revision IS NULL
       OR p_expected_cleanup_revision < 1
       OR p_retry_at IS NULL
       OR p_retry_at <= now()
       OR p_retry_at > now() + interval '15 minutes'
       OR COALESCE(p_error_code, '') !~ '^[A-Z][A-Z0-9_]{0,63}$' THEN
        RAISE EXCEPTION 'cleanup retry arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET cleanup_next_attempt_at = p_retry_at,
        cleanup_manual_review_required =
            (cleanup_attempt_count >= cleanup_attempt_limit),
        cleanup_lease_owner = NULL,
        cleanup_lease_token_hash = NULL,
        cleanup_lease_expires_at = NULL,
        cleanup_lease_deadline_at = NULL,
        cleanup_last_error_code = p_error_code,
        cleanup_revision = cleanup_revision + 1,
        updated_at = now()
    WHERE job_id = p_job_id
      AND state = 'CLEANUP_PENDING'
      AND cleanup_lease_owner = p_supervisor_id
      AND cleanup_lease_token_hash = p_lease_token_hash
      AND cleanup_revision = p_expected_cleanup_revision
      AND cleanup_lease_expires_at > now();

    RETURN FOUND;
END;
$schedule_cleanup_retry$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_cleanup_owner;
ALTER FUNCTION public.sandbox_broker_schedule_cleanup_retry(
    TEXT, TEXT, TEXT, BIGINT, TIMESTAMPTZ, TEXT
) OWNER TO sandbox_broker_cleanup_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_cleanup_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_schedule_cleanup_retry(
    TEXT, TEXT, TEXT, BIGINT, TIMESTAMPTZ, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_schedule_cleanup_retry(
    TEXT, TEXT, TEXT, BIGINT, TIMESTAMPTZ, TEXT
) TO sandbox_broker_supervisor;

       OR p_expected_cleanup_revision IS NULL
       OR p_expected_cleanup_revision < 1
       OR p_lease_seconds IS NULL
       OR p_lease_seconds NOT BETWEEN 10 AND 300 THEN
        RAISE EXCEPTION 'cleanup heartbeat arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET cleanup_lease_expires_at = LEAST(
            now() + make_interval(secs => p_lease_seconds),
            cleanup_lease_deadline_at
        ),
        updated_at = now()
    WHERE job_id = p_job_id
      AND state = 'CLEANUP_PENDING'
      AND cleanup_lease_owner = p_supervisor_id
      AND cleanup_lease_token_hash = p_lease_token_hash
      AND cleanup_revision = p_expected_cleanup_revision
      AND cleanup_lease_expires_at > now()
      AND cleanup_lease_deadline_at > now();

    RETURN FOUND;
END;
$heartbeat_cleanup$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_cleanup_owner;
ALTER FUNCTION public.sandbox_broker_heartbeat_cleanup(
    TEXT, TEXT, TEXT, BIGINT, INTEGER
) OWNER TO sandbox_broker_cleanup_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_cleanup_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_heartbeat_cleanup(
    TEXT, TEXT, TEXT, BIGINT, INTEGER
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_heartbeat_cleanup(
    TEXT, TEXT, TEXT, BIGINT, INTEGER
) TO sandbox_broker_supervisor;


-- Release a supervisor lease only when the caller proves ownership with the
-- one-time token and current cleanup revision. This schedules another attempt;
-- it does not mark the provider resource absent or release tenant quota.
CREATE OR REPLACE FUNCTION public.sandbox_broker_schedule_cleanup_retry(
    p_job_id TEXT,
    p_supervisor_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_cleanup_revision BIGINT,
    p_retry_at TIMESTAMPTZ,
    p_error_code TEXT
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $schedule_cleanup_retry$
BEGIN
    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_supervisor_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_cleanup_revision IS NULL
       OR p_expected_cleanup_revision < 1
       OR p_retry_at IS NULL
       OR p_retry_at <= now()
       OR p_retry_at > now() + interval '15 minutes'
       OR COALESCE(p_error_code, '') !~ '^[A-Z][A-Z0-9_]{0,63}$' THEN
        RAISE EXCEPTION 'cleanup retry arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET cleanup_next_attempt_at = p_retry_at,
        cleanup_manual_review_required =
            (cleanup_attempt_count >= cleanup_attempt_limit),
        cleanup_lease_owner = NULL,
        cleanup_lease_token_hash = NULL,
        cleanup_lease_expires_at = NULL,
        cleanup_lease_deadline_at = NULL,
        cleanup_last_error_code = p_error_code,
        cleanup_revision = cleanup_revision + 1,
        updated_at = now()
    WHERE job_id = p_job_id
      AND state = 'CLEANUP_PENDING'
      AND cleanup_lease_owner = p_supervisor_id
      AND cleanup_lease_token_hash = p_lease_token_hash
      AND cleanup_revision = p_expected_cleanup_revision
      AND cleanup_lease_expires_at > now();

    RETURN FOUND;
END;
$schedule_cleanup_retry$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_cleanup_owner;
ALTER FUNCTION public.sandbox_broker_schedule_cleanup_retry(
    TEXT, TEXT, TEXT, BIGINT, TIMESTAMPTZ, TEXT
) OWNER TO sandbox_broker_cleanup_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_cleanup_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_schedule_cleanup_retry(
    TEXT, TEXT, TEXT, BIGINT, TIMESTAMPTZ, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_schedule_cleanup_retry(
    TEXT, TEXT, TEXT, BIGINT, TIMESTAMPTZ, TEXT
) TO sandbox_broker_supervisor;
