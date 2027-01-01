-- Base schema for the dedicated, isolated generated-project QA broker.
-- Apply only to a separately provisioned broker database after creating the
-- three service roles out-of-band. Never apply this to Grox production Neon.
-- This migration creates durable job metadata only; it does not execute code,
-- create workers, or grant direct table access to service roles.

BEGIN;

DO $preflight$
DECLARE
    required_role TEXT;
BEGIN
    FOREACH required_role IN ARRAY ARRAY[
        'sandbox_broker_api',
        'sandbox_broker_worker',
        'sandbox_broker_supervisor'
    ]
    LOOP
        IF NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = required_role
        ) THEN
            RAISE EXCEPTION
                'required dedicated QA broker role is missing: %', required_role;
        END IF;
    END LOOP;

    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'sandbox_broker_worker' AND rolcanlogin
    ) THEN
        RAISE EXCEPTION 'QA broker worker role must be NOLOGIN and receive no database credentials';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM pg_catalog.pg_roles role
        WHERE role.rolname IN (
            'sandbox_broker_api',
            'sandbox_broker_worker',
            'sandbox_broker_supervisor'
        )
          AND (
              role.rolsuper OR role.rolcreatedb OR role.rolcreaterole
              OR role.rolbypassrls OR role.rolreplication
          )
    ) THEN
        RAISE EXCEPTION 'QA broker service roles must not have elevated attributes';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM pg_catalog.pg_auth_members membership
        JOIN pg_catalog.pg_roles role
          ON role.oid IN (membership.roleid, membership.member)
        WHERE role.rolname IN (
            'sandbox_broker_api',
            'sandbox_broker_worker',
            'sandbox_broker_supervisor'
        )
    ) THEN
        RAISE EXCEPTION 'QA broker service roles must not participate in role memberships';
    END IF;
END;
$preflight$;

CREATE TABLE IF NOT EXISTS public.sandbox_broker_jobs (
    job_id TEXT PRIMARY KEY
        DEFAULT pg_catalog.gen_random_uuid()::text
        CHECK (job_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'),
    idempotency_key TEXT NOT NULL UNIQUE
        CHECK (idempotency_key ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{15,127}$'),
    tenant_id TEXT NOT NULL
        CHECK (tenant_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'),
    artifact_ref TEXT NOT NULL,
    artifact_sha256 CHAR(64) NOT NULL
        CHECK (artifact_sha256 ~ '^[0-9a-f]{64}$'),
    platform TEXT NOT NULL CHECK (platform = 'Discord'),
    qa_profile TEXT NOT NULL CHECK (qa_profile = 'discord-offline-v1'),
    state TEXT NOT NULL DEFAULT 'QUEUED'
        CHECK (state IN (
            'QUEUED', 'RUNNING', 'CLEANUP_PENDING',
            'PASSED', 'FAILED', 'TIMED_OUT',
            'UNSUPPORTED_DEPENDENCY', 'INFRA_ERROR',
            'CANCELLED', 'NEEDS_RECONCILIATION'
        )),
    attempt_count INTEGER NOT NULL DEFAULT 0
        CHECK (attempt_count >= 0),
    attempt_limit INTEGER NOT NULL DEFAULT 2
        CHECK (attempt_limit BETWEEN 1 AND 3),
    CHECK (attempt_count <= attempt_limit),
    deadline_seconds INTEGER NOT NULL DEFAULT 300
        CHECK (deadline_seconds BETWEEN 30 AND 900),
    deadline_at TIMESTAMPTZ NOT NULL,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    lease_owner TEXT,
    lease_token_hash CHAR(64),
    lease_expires_at TIMESTAMPTZ,
    lease_deadline_at TIMESTAMPTZ,
    revision BIGINT NOT NULL DEFAULT 0 CHECK (revision >= 0),
    outcome_candidate JSONB
        CHECK (outcome_candidate IS NULL OR (
            jsonb_typeof(outcome_candidate) = 'object'
            AND octet_length(outcome_candidate::text) <= 8192
        )),
    result_status TEXT
        CHECK (result_status IS NULL OR result_status IN (
            'PASSED', 'FAILED', 'TIMED_OUT',
            'UNSUPPORTED_DEPENDENCY', 'INFRA_ERROR'
        )),
    cleanup_succeeded BOOLEAN,
    worker_isolation_confirmed BOOLEAN,
    checks_passed BOOLEAN,
    health_check_passed BOOLEAN,
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    last_error_code TEXT
        CHECK (last_error_code IS NULL OR last_error_code ~ '^[A-Z][A-Z0-9_]{0,63}$'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CHECK (artifact_ref = 'sha256:' || artifact_sha256),
    CHECK (deadline_at > created_at),
    CHECK (
        (lease_owner IS NULL AND lease_token_hash IS NULL
         AND lease_expires_at IS NULL AND lease_deadline_at IS NULL)
        OR
        (lease_owner IS NOT NULL
         AND lease_owner ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
         AND lease_token_hash IS NOT NULL
         AND lease_token_hash ~ '^[0-9a-f]{64}$'
         AND lease_expires_at IS NOT NULL
         AND lease_deadline_at IS NOT NULL
         AND lease_deadline_at >= lease_expires_at
         AND lease_deadline_at <= deadline_at)
    ),
    CHECK (
        state = 'RUNNING'
        OR (
            lease_owner IS NULL AND lease_token_hash IS NULL
            AND lease_expires_at IS NULL AND lease_deadline_at IS NULL
        )
    ),
    CHECK (
        state <> 'RUNNING'
        OR (lease_owner IS NOT NULL AND attempt_count > 0 AND started_at IS NOT NULL)
    ),
    CHECK (
        state <> 'PASSED'
        OR (
            result_status = 'PASSED'
            AND cleanup_succeeded IS TRUE
            AND worker_isolation_confirmed IS TRUE
            AND checks_passed IS TRUE
            AND health_check_passed IS TRUE
            AND finished_at IS NOT NULL
            AND lease_owner IS NULL
        )
    ),
    CHECK (
        state NOT IN ('FAILED', 'TIMED_OUT', 'UNSUPPORTED_DEPENDENCY', 'INFRA_ERROR')
        OR (result_status = state AND finished_at IS NOT NULL AND lease_owner IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_claim_idx
    ON public.sandbox_broker_jobs (next_attempt_at, created_at, job_id)
    WHERE state = 'QUEUED';

CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_expired_lease_idx
    ON public.sandbox_broker_jobs (lease_expires_at, job_id)
    WHERE state = 'RUNNING';

CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_deadline_idx
    ON public.sandbox_broker_jobs (deadline_at, job_id)
    WHERE state IN ('QUEUED', 'RUNNING', 'CLEANUP_PENDING');

-- Revoke any pre-existing direct table grants as well as preventing new ones.
-- The runtime roles must use only the narrowly scoped SECURITY DEFINER APIs.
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


-- The worker receives no database credentials and must never connect here.

COMMIT;
