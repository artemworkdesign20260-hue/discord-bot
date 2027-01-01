BEGIN;

-- Durable supervisor cleanup claims. Apply only to the dedicated broker DB.
-- Requires the broker base schema and service roles to have been provisioned first.
-- This migration does not call providers, finalize jobs, or release quota.

DO $preflight$
DECLARE
    missing_column TEXT;
BEGIN
    IF to_regclass('public.sandbox_broker_jobs') IS NULL THEN
        RAISE EXCEPTION
            'sandbox broker base table is missing; provision the dedicated broker schema first';
    END IF;

    SELECT required.column_name
    INTO missing_column
    FROM unnest(ARRAY[
        'job_id', 'tenant_id', 'outcome_candidate', 'revision', 'state', 'updated_at'
    ]) AS required(column_name)
    WHERE NOT EXISTS (
        SELECT 1
        FROM pg_catalog.pg_attribute attribute
        WHERE attribute.attrelid = 'public.sandbox_broker_jobs'::regclass
          AND attribute.attname = required.column_name
          AND attribute.attnum > 0
          AND NOT attribute.attisdropped
    )
    LIMIT 1;

    IF missing_column IS NOT NULL THEN
        RAISE EXCEPTION
            'sandbox_broker_jobs is missing required base column: %',
            missing_column;
    END IF;

    IF EXISTS (
        SELECT 1
        FROM unnest(ARRAY[
            'sandbox_broker_api', 'sandbox_broker_worker', 'sandbox_broker_supervisor'
        ]) AS required(role_name)
        WHERE NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_roles role
            WHERE role.rolname = required.role_name
        )
    ) THEN
        RAISE EXCEPTION
            'sandbox broker API, worker, and supervisor roles must exist before this migration';
    END IF;

    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'sandbox_broker_worker' AND rolcanlogin
    ) THEN
        RAISE EXCEPTION 'broker worker role must be NOLOGIN and receive no database credentials';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM pg_catalog.pg_roles role
        WHERE role.rolname IN (
            'sandbox_broker_api', 'sandbox_broker_worker', 'sandbox_broker_supervisor'
        )
          AND (
              role.rolsuper
              OR role.rolcreatedb
              OR role.rolcreaterole
              OR role.rolbypassrls
              OR role.rolreplication
          )
    ) THEN
        RAISE EXCEPTION
            'sandbox broker API, worker, and supervisor roles must not have elevated attributes';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM pg_catalog.pg_auth_members membership
        JOIN pg_catalog.pg_roles role
          ON role.oid IN (membership.roleid, membership.member)
        WHERE role.rolname IN (
            'sandbox_broker_api', 'sandbox_broker_worker', 'sandbox_broker_supervisor'
        )
    ) THEN
        RAISE EXCEPTION
            'sandbox broker API, worker, and supervisor roles must not participate in role memberships';
    END IF;

    -- The SECURITY DEFINER owner is deliberately NOBYPASSRLS and is not
    -- the table owner. Reject RLS-enabled base tables until an explicit,
    -- reviewed policy design exists; otherwise cleanup calls may silently
    -- see or update zero rows (or behave differently under FORCE ROW LEVEL SECURITY).
    IF EXISTS (
        SELECT 1
        FROM pg_catalog.pg_class relation
        WHERE relation.oid = 'public.sandbox_broker_jobs'::regclass
          AND relation.relrowsecurity
    ) THEN
        RAISE EXCEPTION
            'sandbox_broker_jobs has row-level security enabled; provision an explicitly reviewed cleanup policy first';
    END IF;
END;
$preflight$;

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

-- Refuse a pre-existing owner role that has members: any member could
-- SET ROLE and inherit the SECURITY DEFINER function owner's table rights.
DO $owner_membership$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM pg_catalog.pg_auth_members membership
        WHERE membership.roleid = (
            SELECT role.oid
            FROM pg_catalog.pg_roles role
            WHERE role.rolname = 'sandbox_broker_cleanup_owner'
        )
        OR membership.member = (
            SELECT role.oid
            FROM pg_catalog.pg_roles role
            WHERE role.rolname = 'sandbox_broker_cleanup_owner'
        )
    ) THEN
        RAISE EXCEPTION
            'sandbox_broker_cleanup_owner must not participate in role memberships';
    END IF;
END;
$owner_membership$;

ALTER ROLE sandbox_broker_cleanup_owner
    NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;

-- PostgreSQL requires the migration role to be able to SET ROLE to the new
-- function owner when transferring ownership. Grant temporary membership,
-- then revoke it after all three ALTER FUNCTION statements have completed.
GRANT sandbox_broker_cleanup_owner TO CURRENT_USER;

-- Cleanup and job operations are exposed only through fenced SECURITY DEFINER
-- functions; do not preserve legacy direct grants to runtime roles or PUBLIC.
REVOKE ALL ON TABLE public.sandbox_broker_jobs
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
-- Remove legacy direct table grants to every role except the table owner and
-- the two dedicated NOLOGIN SECURITY DEFINER owners. PUBLIC and runtime-role
-- grants are revoked explicitly above; this also clears unknown stale grantees.
DO $table_acl_hardening$
DECLARE
    grantee_record RECORD;
BEGIN
    FOR grantee_record IN
        SELECT DISTINCT role.rolname
        FROM pg_catalog.pg_class relation
        CROSS JOIN LATERAL pg_catalog.aclexplode(
            COALESCE(
                relation.relacl,
                pg_catalog.acldefault('r', relation.relowner)
            )
        ) privilege
        JOIN pg_catalog.pg_roles role ON role.oid = privilege.grantee
        WHERE relation.oid = 'public.sandbox_broker_jobs'::regclass
          AND privilege.grantee <> relation.relowner
          AND role.rolname NOT IN (
              'sandbox_broker_job_api_owner',
              'sandbox_broker_cleanup_owner'
          )
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON TABLE public.sandbox_broker_jobs FROM %I CASCADE',
            grantee_record.rolname
        );
    END LOOP;
END;
$table_acl_hardening$;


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
    DROP CONSTRAINT IF EXISTS sandbox_broker_jobs_cleanup_attempts_bounded_check;
ALTER TABLE public.sandbox_broker_jobs
    ADD CONSTRAINT sandbox_broker_jobs_cleanup_attempts_bounded_check
    CHECK (cleanup_attempt_count <= cleanup_attempt_limit);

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

    -- An expired lease may belong to a supervisor whose provider-side
    -- delete request is still in flight. A DB fencing token cannot cancel
    -- that request, so never issue another cleanup attempt automatically.
    -- Quarantine every expired leased job for exact-resource reconciliation.
    UPDATE public.sandbox_broker_jobs
    SET state = 'NEEDS_RECONCILIATION',
        cleanup_manual_review_required = TRUE,
        cleanup_lease_owner = NULL,
        cleanup_lease_token_hash = NULL,
        cleanup_lease_expires_at = NULL,
        cleanup_lease_deadline_at = NULL,
        cleanup_last_error_code = COALESCE(
            cleanup_last_error_code, 'CLEANUP_LEASE_EXPIRED_REQUIRES_RECONCILIATION'
        ),
        last_error_code = COALESCE(
            last_error_code, 'CLEANUP_LEASE_EXPIRED_REQUIRES_RECONCILIATION'
        ),
        cleanup_revision = cleanup_revision + 1,
        updated_at = clock_timestamp()
    WHERE job_id IN (
        SELECT job_id
        FROM public.sandbox_broker_jobs
        WHERE state = 'CLEANUP_PENDING'
          AND cleanup_lease_owner IS NOT NULL
          AND cleanup_lease_expires_at <= clock_timestamp()
          AND cleanup_manual_review_required = FALSE
        ORDER BY cleanup_lease_expires_at ASC, job_id ASC
        LIMIT 100
        FOR UPDATE SKIP LOCKED
    );

    -- Jobs that exhausted attempts without an active lease are also quarantined.
    UPDATE public.sandbox_broker_jobs
    SET cleanup_manual_review_required = TRUE,
        cleanup_last_error_code = COALESCE(
            cleanup_last_error_code, 'ATTEMPTS_EXHAUSTED'
        ),
        cleanup_revision = cleanup_revision + 1,
        updated_at = clock_timestamp()
    WHERE state = 'CLEANUP_PENDING'
      AND cleanup_attempt_count >= cleanup_attempt_limit
      AND cleanup_manual_review_required = FALSE
      AND cleanup_lease_owner IS NULL;

    SELECT job_id
    INTO selected_job
    FROM public.sandbox_broker_jobs
    WHERE state = 'CLEANUP_PENDING'
      AND cleanup_next_attempt_at <= clock_timestamp()
      AND cleanup_manual_review_required = FALSE
      AND cleanup_attempt_count < cleanup_attempt_limit
      AND cleanup_lease_owner IS NULL
      AND cleanup_lease_expires_at IS NULL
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
        cleanup_lease_expires_at = clock_timestamp() + make_interval(secs => p_lease_seconds),
        cleanup_lease_deadline_at = clock_timestamp() + interval '10 minutes',
        cleanup_last_attempt_at = clock_timestamp(),
        cleanup_revision = cleanup_revision + 1,
        updated_at = clock_timestamp()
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
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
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
    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_supervisor_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_cleanup_revision IS NULL
       OR p_expected_cleanup_revision < 1
       OR p_lease_seconds IS NULL
       OR p_lease_seconds NOT BETWEEN 10 AND 300 THEN
        RAISE EXCEPTION 'cleanup heartbeat arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET cleanup_lease_expires_at = LEAST(
            clock_timestamp() + make_interval(secs => p_lease_seconds),
            cleanup_lease_deadline_at
        ),
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND state = 'CLEANUP_PENDING'
      AND cleanup_lease_owner = p_supervisor_id
      AND cleanup_lease_token_hash = p_lease_token_hash
      AND cleanup_revision = p_expected_cleanup_revision
      AND cleanup_lease_expires_at > clock_timestamp()
      AND cleanup_lease_deadline_at > clock_timestamp();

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
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_heartbeat_cleanup(
    TEXT, TEXT, TEXT, BIGINT, INTEGER
) TO sandbox_broker_supervisor;


-- Retry scheduling is intentionally disabled until authenticated provider
-- reconciliation evidence is bound to the exact resource and attempt. This
-- function currently fails closed and never releases the lease or quota.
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
       OR p_retry_at <= clock_timestamp()
       OR p_retry_at > clock_timestamp() + interval '15 minutes'
       OR COALESCE(p_error_code, '') !~ '^[A-Z][A-Z0-9_]{0,63}$' THEN
        RAISE EXCEPTION 'cleanup retry arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    -- Deliberately disable automatic retry until the exact provider resource,
    -- destroy operation, and authenticated reconciliation receipt are durably
    -- bound to this job and attempt. A database lease cannot prove that an
    -- in-flight provider delete has stopped or succeeded.
    RAISE EXCEPTION
        'automated cleanup retry is disabled until authenticated provider reconciliation evidence is required'
        USING ERRCODE = '55000';
END;
$schedule_cleanup_retry$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_cleanup_owner;
ALTER FUNCTION public.sandbox_broker_schedule_cleanup_retry(
    TEXT, TEXT, TEXT, BIGINT, TIMESTAMPTZ, TEXT
) OWNER TO sandbox_broker_cleanup_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_cleanup_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_schedule_cleanup_retry(
    TEXT, TEXT, TEXT, BIGINT, TIMESTAMPTZ, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_schedule_cleanup_retry(
    TEXT, TEXT, TEXT, BIGINT, TIMESTAMPTZ, TEXT
) TO sandbox_broker_supervisor;

-- CREATE OR REPLACE preserves an existing function ACL. Remove every old
-- grantee except the function owner and the dedicated supervisor role, then
-- re-grant the intended single execution role. This makes reruns fail closed.
DO $acl_hardening$
DECLARE
    function_record RECORD;
    grantee_record RECORD;
BEGIN
    IF (
        SELECT count(*)
        FROM pg_catalog.pg_proc procedure
        JOIN pg_catalog.pg_namespace namespace
          ON namespace.oid = procedure.pronamespace
        WHERE namespace.nspname = 'public'
          AND (
              (procedure.proname = 'sandbox_broker_claim_cleanup'
               AND pg_catalog.oidvectortypes(procedure.proargtypes)
                   = 'text, text, integer')
              OR
              (procedure.proname = 'sandbox_broker_heartbeat_cleanup'
               AND pg_catalog.oidvectortypes(procedure.proargtypes)
                   = 'text, text, text, bigint, integer')
              OR
              (procedure.proname = 'sandbox_broker_schedule_cleanup_retry'
               AND pg_catalog.oidvectortypes(procedure.proargtypes)
                   = 'text, text, text, bigint, timestamp with time zone, text')
          )
    ) <> 3 THEN
        RAISE EXCEPTION
            'expected exactly three dedicated broker cleanup functions before ACL hardening';
    END IF;

    FOR function_record IN
        SELECT
            procedure.oid,
            procedure.proname,
            pg_catalog.oidvectortypes(procedure.proargtypes) AS identity_arguments,
            procedure.proowner,
            supervisor.oid AS supervisor_oid
        FROM pg_catalog.pg_proc procedure
        JOIN pg_catalog.pg_namespace namespace
          ON namespace.oid = procedure.pronamespace
        JOIN pg_catalog.pg_roles supervisor
          ON supervisor.rolname = 'sandbox_broker_supervisor'
        WHERE namespace.nspname = 'public'
          AND (
              (procedure.proname = 'sandbox_broker_claim_cleanup'
               AND pg_catalog.oidvectortypes(procedure.proargtypes)
                   = 'text, text, integer')
              OR
              (procedure.proname = 'sandbox_broker_heartbeat_cleanup'
               AND pg_catalog.oidvectortypes(procedure.proargtypes)
                   = 'text, text, text, bigint, integer')
              OR
              (procedure.proname = 'sandbox_broker_schedule_cleanup_retry'
               AND pg_catalog.oidvectortypes(procedure.proargtypes)
                   = 'text, text, text, bigint, timestamp with time zone, text')
          )
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.%I(%s) FROM PUBLIC CASCADE',
            function_record.proname,
            function_record.identity_arguments
        ) CASCADE;

        FOR grantee_record IN
            SELECT DISTINCT role.rolname
            FROM pg_catalog.pg_proc procedure
            CROSS JOIN LATERAL pg_catalog.aclexplode(
                COALESCE(
                    procedure.proacl,
                    pg_catalog.acldefault('f', procedure.proowner)
                )
            ) privilege
            JOIN pg_catalog.pg_roles role ON role.oid = privilege.grantee
            WHERE procedure.oid = function_record.oid
              AND privilege.grantee NOT IN (
                  function_record.proowner,
                  function_record.supervisor_oid
              )
        LOOP
            EXECUTE pg_catalog.format(
                'REVOKE ALL ON FUNCTION public.%I(%s) FROM %I CASCADE',
                function_record.proname,
                function_record.identity_arguments,
                grantee_record.rolname
            ) CASCADE;
        END LOOP;

        -- The supervisor may execute these functions but must never delegate
        -- that privilege to another role, including after a migration rerun.
        EXECUTE pg_catalog.format(
            'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.%I(%s) FROM sandbox_broker_supervisor CASCADE',
            function_record.proname,
            function_record.identity_arguments
        );
        EXECUTE pg_catalog.format(
            'GRANT EXECUTE ON FUNCTION public.%I(%s) TO sandbox_broker_supervisor',
            function_record.proname,
            function_record.identity_arguments
        );
    END LOOP;
END;
$acl_hardening$;

REVOKE sandbox_broker_cleanup_owner FROM CURRENT_USER;

COMMIT;
