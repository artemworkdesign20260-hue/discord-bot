BEGIN;

-- Narrow, fenced job APIs for the dedicated QA broker database.
-- Apply after 20261220e and after provisioning the dedicated broker roles.
-- Never apply this migration to Grox production Neon.

DO $preflight$
BEGIN
    IF to_regclass('public.sandbox_broker_jobs') IS NULL THEN
        RAISE EXCEPTION 'sandbox_broker_jobs base table is required';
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
        RAISE EXCEPTION 'broker API, worker, and supervisor roles must exist before this migration';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'sandbox_broker_worker' AND rolcanlogin
    ) THEN
        RAISE EXCEPTION 'broker worker role must be NOLOGIN and receive no database credentials';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname IN ('sandbox_broker_api', 'sandbox_broker_worker', 'sandbox_broker_supervisor')
          AND (rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls OR rolreplication)
    ) THEN
        RAISE EXCEPTION 'broker API, worker, and supervisor roles must be unprivileged';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_auth_members membership
        JOIN pg_catalog.pg_roles role ON role.oid IN (membership.roleid, membership.member)
        WHERE role.rolname IN ('sandbox_broker_api', 'sandbox_broker_worker', 'sandbox_broker_supervisor')
    ) THEN
        RAISE EXCEPTION 'broker API, worker, and supervisor roles must not participate in role memberships';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_class relation
        WHERE relation.oid = 'public.sandbox_broker_jobs'::regclass
          AND relation.relrowsecurity
    ) THEN
        RAISE EXCEPTION 'broker jobs RLS requires a separately reviewed function policy';
    END IF;
END;
$preflight$;

-- Upgrade a previously-created empty base table safely. Existing jobs without
-- their original duration cannot be backfilled truthfully, so fail closed.
DO $deadline_column$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_attribute
        WHERE attrelid = 'public.sandbox_broker_jobs'::regclass
          AND attname = 'deadline_seconds' AND NOT attisdropped
    ) AND EXISTS (SELECT 1 FROM public.sandbox_broker_jobs) THEN
        RAISE EXCEPTION 'cannot add deadline_seconds while broker jobs already exist; reconcile them first';
    END IF;
END;
$deadline_column$;

ALTER TABLE public.sandbox_broker_jobs
    ADD COLUMN IF NOT EXISTS deadline_seconds INTEGER NOT NULL DEFAULT 300
    CHECK (deadline_seconds BETWEEN 30 AND 900);

-- Reassert the no-direct-table-access boundary on upgrades and reruns.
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


DO $owner_role$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'sandbox_broker_job_api_owner'
    ) THEN
        CREATE ROLE sandbox_broker_job_api_owner NOLOGIN;
    END IF;
END;
$owner_role$;

DO $owner_membership$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_auth_members membership
        WHERE membership.roleid = (
            SELECT oid FROM pg_catalog.pg_roles WHERE rolname = 'sandbox_broker_job_api_owner'
        ) OR membership.member = (
            SELECT oid FROM pg_catalog.pg_roles WHERE rolname = 'sandbox_broker_job_api_owner'
        )
    ) THEN
        RAISE EXCEPTION 'sandbox_broker_job_api_owner must not participate in role memberships';
    END IF;
END;
$owner_membership$;

ALTER ROLE sandbox_broker_job_api_owner
    NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
GRANT sandbox_broker_job_api_owner TO CURRENT_USER;
GRANT USAGE ON SCHEMA public TO sandbox_broker_job_api_owner;
GRANT SELECT, INSERT, UPDATE ON public.sandbox_broker_jobs
    TO sandbox_broker_job_api_owner;

CREATE OR REPLACE FUNCTION public.sandbox_broker_enqueue_job(
    p_idempotency_key TEXT,
    p_tenant_id TEXT,
    p_artifact_sha256 TEXT,
    p_deadline_seconds INTEGER,
    p_attempt_limit INTEGER DEFAULT 2
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $enqueue$
DECLARE
    existing_job RECORD;
    created_job JSONB;
BEGIN
    IF COALESCE(p_idempotency_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{15,127}$'
       OR COALESCE(p_tenant_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_artifact_sha256, '') !~ '^[0-9a-f]{64}$'
       OR p_deadline_seconds IS NULL OR p_deadline_seconds NOT BETWEEN 30 AND 900
       OR p_attempt_limit IS NULL OR p_attempt_limit NOT BETWEEN 1 AND 3 THEN
        RAISE EXCEPTION 'broker enqueue arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT job_id, tenant_id, artifact_sha256, platform, qa_profile,
           deadline_seconds, attempt_limit
    INTO existing_job
    FROM public.sandbox_broker_jobs
    WHERE idempotency_key = p_idempotency_key;

    IF FOUND THEN
        IF existing_job.tenant_id <> p_tenant_id
           OR existing_job.artifact_sha256 <> p_artifact_sha256
           OR existing_job.platform <> 'Discord'
           OR existing_job.qa_profile <> 'discord-offline-v1'
           OR existing_job.deadline_seconds <> p_deadline_seconds
           OR existing_job.attempt_limit <> p_attempt_limit THEN
            RAISE EXCEPTION 'idempotency key conflicts with a different QA submission'
                USING ERRCODE = '23505';
        END IF;
        RETURN pg_catalog.jsonb_build_object(
            'job_id', existing_job.job_id,
            'state', 'EXISTING',
            'artifact_sha256', existing_job.artifact_sha256
        );
    END IF;

    INSERT INTO public.sandbox_broker_jobs (
        idempotency_key, tenant_id, artifact_ref, artifact_sha256,
        platform, qa_profile, deadline_seconds, deadline_at, attempt_limit
    )
    VALUES (
        p_idempotency_key, p_tenant_id, 'sha256:' || p_artifact_sha256,
        p_artifact_sha256, 'Discord', 'discord-offline-v1', p_deadline_seconds,
        clock_timestamp() + pg_catalog.make_interval(secs => p_deadline_seconds),
        p_attempt_limit
    )
    ON CONFLICT (idempotency_key) DO NOTHING
    RETURNING pg_catalog.jsonb_build_object(
        'job_id', job_id, 'state', state, 'artifact_sha256', artifact_sha256
    ) INTO created_job;

    IF created_job IS NOT NULL THEN
        RETURN created_job;
    END IF;

    SELECT job_id, tenant_id, artifact_sha256, platform, qa_profile,
           deadline_seconds, attempt_limit
    INTO existing_job
    FROM public.sandbox_broker_jobs
    WHERE idempotency_key = p_idempotency_key;

    IF NOT FOUND OR existing_job.tenant_id <> p_tenant_id
       OR existing_job.artifact_sha256 <> p_artifact_sha256
       OR existing_job.platform <> 'Discord'
       OR existing_job.qa_profile <> 'discord-offline-v1'
       OR existing_job.deadline_seconds <> p_deadline_seconds
       OR existing_job.attempt_limit <> p_attempt_limit THEN
        RAISE EXCEPTION 'idempotency key raced with a conflicting QA submission'
            USING ERRCODE = '23505';
    END IF;

    RETURN pg_catalog.jsonb_build_object(
        'job_id', existing_job.job_id,
        'state', 'EXISTING',
        'artifact_sha256', existing_job.artifact_sha256
    );
END;
$enqueue$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_claim_job(
    p_supervisor_id TEXT,
    p_lease_token_hash TEXT,
    p_lease_seconds INTEGER DEFAULT 60
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $claim$
DECLARE
    selected_job TEXT;
    claimed JSONB;
BEGIN
    IF COALESCE(p_supervisor_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_lease_seconds IS NULL OR p_lease_seconds NOT BETWEEN 10 AND 300 THEN
        RAISE EXCEPTION 'broker claim arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    -- An expired execution lease does not prove that the old worker stopped.
    -- Quarantine it, clear its database lease, and never requeue it automatically.
    -- A stale worker is then fenced out by both state and cleared lease identity.
    UPDATE public.sandbox_broker_jobs
    SET state = 'NEEDS_RECONCILIATION',
        lease_owner = NULL,
        lease_token_hash = NULL,
        lease_expires_at = NULL,
        lease_deadline_at = NULL,
        revision = revision + 1,
        last_error_code = 'EXECUTION_LEASE_EXPIRED_REQUIRES_RECONCILIATION',
        updated_at = clock_timestamp()
    WHERE state = 'RUNNING'
      AND (
          lease_expires_at <= clock_timestamp()
          OR lease_deadline_at <= clock_timestamp()
      );

    UPDATE public.sandbox_broker_jobs
    SET state = 'TIMED_OUT',
        result_status = 'TIMED_OUT',
        finished_at = clock_timestamp(),
        last_error_code = 'JOB_DEADLINE_EXCEEDED',
        updated_at = clock_timestamp()
    WHERE state = 'QUEUED' AND deadline_at <= clock_timestamp();

    SELECT job_id INTO selected_job
    FROM public.sandbox_broker_jobs
    WHERE state = 'QUEUED'
      AND next_attempt_at <= clock_timestamp()
      AND deadline_at > clock_timestamp()
      AND attempt_count < attempt_limit
    ORDER BY next_attempt_at, created_at, job_id
    LIMIT 1
    FOR UPDATE SKIP LOCKED;

    IF NOT FOUND THEN
        RETURN NULL;
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET state = 'RUNNING',
        attempt_count = attempt_count + 1,
        lease_owner = p_supervisor_id,
        lease_token_hash = p_lease_token_hash,
        lease_expires_at = LEAST(
            clock_timestamp() + pg_catalog.make_interval(secs => p_lease_seconds),
            deadline_at
        ),
        lease_deadline_at = deadline_at,
        revision = revision + 1,
        started_at = COALESCE(started_at, clock_timestamp()),
        updated_at = clock_timestamp()
    WHERE job_id = selected_job AND state = 'QUEUED'
    RETURNING pg_catalog.jsonb_build_object(
        'job_id', job_id,
        'tenant_id', tenant_id,
        'artifact_ref', artifact_ref,
        'artifact_sha256', artifact_sha256,
        'platform', platform,
        'qa_profile', qa_profile,
        'attempt_count', attempt_count,
        'revision', revision,
        'deadline_at', deadline_at,
        'lease_expires_at', lease_expires_at
    ) INTO claimed;

    RETURN claimed;
END;
$claim$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_heartbeat_job(
    p_job_id TEXT,
    p_supervisor_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_revision BIGINT,
    p_lease_seconds INTEGER DEFAULT 60
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $heartbeat$
BEGIN
    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(p_supervisor_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 1
       OR p_lease_seconds IS NULL OR p_lease_seconds NOT BETWEEN 10 AND 300 THEN
        RAISE EXCEPTION 'broker heartbeat arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET lease_expires_at = LEAST(
            clock_timestamp() + pg_catalog.make_interval(secs => p_lease_seconds),
            lease_deadline_at
        ),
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
$heartbeat$;

-- Transfer ownership to a dedicated NOLOGIN role, then expose only the
-- enqueue entry point to API and claim/heartbeat to Supervisor. worker has no DB access.
GRANT CREATE ON SCHEMA public TO sandbox_broker_job_api_owner;
ALTER FUNCTION public.sandbox_broker_enqueue_job(TEXT, TEXT, TEXT, INTEGER, INTEGER)
    OWNER TO sandbox_broker_job_api_owner;
ALTER FUNCTION public.sandbox_broker_claim_job(TEXT, TEXT, INTEGER)
    OWNER TO sandbox_broker_job_api_owner;
ALTER FUNCTION public.sandbox_broker_heartbeat_job(TEXT, TEXT, TEXT, BIGINT, INTEGER)
    OWNER TO sandbox_broker_job_api_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_job_api_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_enqueue_job(TEXT, TEXT, TEXT, INTEGER, INTEGER)
    FROM PUBLIC, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_enqueue_job(TEXT, TEXT, TEXT, INTEGER, INTEGER)
    TO sandbox_broker_api;
REVOKE ALL ON FUNCTION public.sandbox_broker_claim_job(TEXT, TEXT, INTEGER)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_claim_job(TEXT, TEXT, INTEGER)
    TO sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_heartbeat_job(TEXT, TEXT, TEXT, BIGINT, INTEGER)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_heartbeat_job(TEXT, TEXT, TEXT, BIGINT, INTEGER)
    TO sandbox_broker_supervisor;


-- CREATE OR REPLACE preserves an existing function ACL. Remove all legacy
-- grantees except each function's dedicated service role and its NOLOGIN owner.
-- This prevents a pre-existing grant to an unrelated role from surviving reruns.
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
              (procedure.proname = 'sandbox_broker_enqueue_job'
               AND pg_catalog.oidvectortypes(procedure.proargtypes)
                   = 'text, text, text, integer, integer')
              OR
              (procedure.proname = 'sandbox_broker_claim_job'
               AND pg_catalog.oidvectortypes(procedure.proargtypes)
                   = 'text, text, integer')
              OR
              (procedure.proname = 'sandbox_broker_heartbeat_job'
               AND pg_catalog.oidvectortypes(procedure.proargtypes)
                   = 'text, text, text, bigint, integer')
          )
    ) <> 3 THEN
        RAISE EXCEPTION
            'expected exactly three dedicated broker job functions before ACL hardening';
    END IF;

    FOR function_record IN
        SELECT
            procedure.oid,
            procedure.proname,
            pg_catalog.oidvectortypes(procedure.proargtypes) AS identity_arguments,
            procedure.proowner,
            allowed_role.oid AS allowed_role_oid,
            allowed_role.rolname AS allowed_role_name
        FROM pg_catalog.pg_proc procedure
        JOIN pg_catalog.pg_namespace namespace
          ON namespace.oid = procedure.pronamespace
        JOIN pg_catalog.pg_roles allowed_role
          ON allowed_role.rolname = CASE procedure.proname
              WHEN 'sandbox_broker_enqueue_job' THEN 'sandbox_broker_api'
              WHEN 'sandbox_broker_claim_job' THEN 'sandbox_broker_supervisor'
              WHEN 'sandbox_broker_heartbeat_job' THEN 'sandbox_broker_supervisor'
          END
        WHERE namespace.nspname = 'public'
          AND (
              (procedure.proname = 'sandbox_broker_enqueue_job'
               AND pg_catalog.oidvectortypes(procedure.proargtypes)
                   = 'text, text, text, integer, integer')
              OR
              (procedure.proname = 'sandbox_broker_claim_job'
               AND pg_catalog.oidvectortypes(procedure.proargtypes)
                   = 'text, text, integer')
              OR
              (procedure.proname = 'sandbox_broker_heartbeat_job'
               AND pg_catalog.oidvectortypes(procedure.proargtypes)
                   = 'text, text, text, bigint, integer')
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
                  function_record.allowed_role_oid
              )
        LOOP
            EXECUTE pg_catalog.format(
                'REVOKE ALL ON FUNCTION public.%I(%s) FROM %I CASCADE',
                function_record.proname,
                function_record.identity_arguments,
                grantee_record.rolname
            ) CASCADE;
        END LOOP;

        EXECUTE pg_catalog.format(
            'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.%I(%s) FROM %I CASCADE',
            function_record.proname,
            function_record.identity_arguments,
            function_record.allowed_role_name
        );
        EXECUTE pg_catalog.format(
            'GRANT EXECUTE ON FUNCTION public.%I(%s) TO %I',
            function_record.proname,
            function_record.identity_arguments,
            function_record.allowed_role_name
        );
    END LOOP;
END;
$acl_hardening$;

REVOKE sandbox_broker_job_api_owner FROM CURRENT_USER;
COMMIT;
