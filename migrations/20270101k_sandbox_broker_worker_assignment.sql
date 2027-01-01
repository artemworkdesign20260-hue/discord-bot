-- Persist the exact worker/image assignment under the current broker lease.
-- Dedicated broker database only. NEVER apply to Grox production Neon.
-- This records assignment identity; it does not launch a worker or attest isolation.
BEGIN;

DO $preflight$
BEGIN
    IF to_regclass('public.sandbox_broker_jobs') IS NULL THEN
        RAISE EXCEPTION 'dedicated sandbox_broker_jobs base table is required';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname IN ('sandbox_broker_api', 'sandbox_broker_worker', 'sandbox_broker_supervisor')
          AND (rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls OR rolreplication)
    ) THEN
        RAISE EXCEPTION 'broker runtime roles have unsafe attributes';
    END IF;
    IF EXISTS (
        SELECT 1 FROM unnest(ARRAY[
            'sandbox_broker_api', 'sandbox_broker_worker', 'sandbox_broker_supervisor'
        ]) AS required(role_name)
        WHERE NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_roles runtime_role
            WHERE runtime_role.rolname = required.role_name
        )
    ) THEN
        RAISE EXCEPTION 'dedicated broker API, worker, and supervisor roles are required';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'sandbox_broker_worker' AND rolcanlogin
    ) THEN
        RAISE EXCEPTION 'broker worker role must remain NOLOGIN';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_class
        WHERE oid = 'public.sandbox_broker_jobs'::regclass
          AND relrowsecurity
    ) THEN
        RAISE EXCEPTION 'sandbox_broker_jobs RLS requires a separately reviewed assignment policy';
    END IF;
END;
$preflight$;

ALTER TABLE public.sandbox_broker_jobs
    ADD COLUMN IF NOT EXISTS assigned_worker_id TEXT,
    ADD COLUMN IF NOT EXISTS assigned_attempt_count INTEGER,
    ADD COLUMN IF NOT EXISTS runner_image_digest CHAR(64),
    ADD COLUMN IF NOT EXISTS worker_assigned_at TIMESTAMPTZ;

ALTER TABLE public.sandbox_broker_jobs
    DROP CONSTRAINT IF EXISTS sandbox_broker_jobs_worker_assignment_shape_check;
ALTER TABLE public.sandbox_broker_jobs
    ADD CONSTRAINT sandbox_broker_jobs_worker_assignment_shape_check CHECK (
        (assigned_worker_id IS NULL AND assigned_attempt_count IS NULL
         AND runner_image_digest IS NULL AND worker_assigned_at IS NULL)
        OR
        (assigned_worker_id IS NOT NULL
         AND assigned_worker_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$'
         AND assigned_attempt_count IS NOT NULL
         AND assigned_attempt_count BETWEEN 1 AND attempt_count
         AND runner_image_digest IS NOT NULL
         AND runner_image_digest ~ '^[0-9a-f]{64}$'
         AND worker_assigned_at IS NOT NULL)
    );

CREATE UNIQUE INDEX IF NOT EXISTS sandbox_broker_jobs_assigned_worker_id_uidx
    ON public.sandbox_broker_jobs (assigned_worker_id)
    WHERE assigned_worker_id IS NOT NULL;

DO $owner_role$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'sandbox_broker_assignment_owner'
    ) THEN
        CREATE ROLE sandbox_broker_assignment_owner NOLOGIN;
    END IF;
END;
$owner_role$;

DO $owner_membership$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_auth_members membership
        WHERE membership.roleid = (
            SELECT oid FROM pg_catalog.pg_roles WHERE rolname = 'sandbox_broker_assignment_owner'
        ) OR membership.member = (
            SELECT oid FROM pg_catalog.pg_roles WHERE rolname = 'sandbox_broker_assignment_owner'
        )
    ) THEN
        RAISE EXCEPTION 'sandbox_broker_assignment_owner must not participate in role memberships';
    END IF;
END;
$owner_membership$;

ALTER ROLE sandbox_broker_assignment_owner
    NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
GRANT sandbox_broker_assignment_owner TO CURRENT_USER;
GRANT USAGE ON SCHEMA public TO sandbox_broker_assignment_owner;
GRANT SELECT, UPDATE ON public.sandbox_broker_jobs TO sandbox_broker_assignment_owner;

-- Remove the earlier, weaker signature before installing the identity-bound form.
DROP FUNCTION IF EXISTS public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, TEXT, TEXT);

CREATE OR REPLACE FUNCTION public.sandbox_broker_assign_worker(
    p_job_id TEXT,
    p_supervisor_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_revision BIGINT,
    p_expected_attempt_count INTEGER,
    p_expected_tenant_id TEXT,
    p_expected_artifact_sha256 TEXT,
    p_worker_id TEXT,
    p_runner_image_digest TEXT
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $assign_worker$
BEGIN
    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(p_supervisor_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 1
       OR p_expected_attempt_count IS NULL OR p_expected_attempt_count < 1
       OR COALESCE(p_expected_tenant_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_expected_artifact_sha256, '') !~ '^[0-9a-f]{64}$'
       OR COALESCE(p_worker_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$'
       OR COALESCE(p_runner_image_digest, '') !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'broker worker assignment arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET assigned_worker_id = p_worker_id,
        assigned_attempt_count = attempt_count,
        runner_image_digest = p_runner_image_digest,
        worker_assigned_at = clock_timestamp(),
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND state = 'RUNNING'
      AND lease_owner = p_supervisor_id
      AND lease_token_hash = p_lease_token_hash
      AND revision = p_expected_revision
      AND attempt_count = p_expected_attempt_count
      AND tenant_id = p_expected_tenant_id
      AND artifact_sha256 = p_expected_artifact_sha256
      AND platform = 'Discord'
      AND qa_profile = 'discord-offline-v1'
      AND lease_expires_at > clock_timestamp()
      AND lease_deadline_at > clock_timestamp()
      AND assigned_attempt_count IS DISTINCT FROM attempt_count;

    RETURN FOUND;
END;
$assign_worker$;

ALTER FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    OWNER TO sandbox_broker_assignment_owner;

REVOKE ALL ON TABLE public.sandbox_broker_jobs
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    TO sandbox_broker_supervisor;
GRANT USAGE ON SCHEMA public TO sandbox_broker_supervisor;

-- CREATE OR REPLACE preserves old ACLs. Remove every stale grantee except
-- the dedicated NOLOGIN owner and the supervisor service role.
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC CASCADE;
DO $function_acl_hardening$
DECLARE
    assignment_oid OID;
    owner_oid OID;
    supervisor_oid OID;
    grantee_record RECORD;
BEGIN
    IF (
        SELECT count(*)
        FROM pg_catalog.pg_proc procedure
        JOIN pg_catalog.pg_namespace namespace
          ON namespace.oid = procedure.pronamespace
        WHERE namespace.nspname = 'public'
          AND procedure.proname = 'sandbox_broker_assign_worker'
          AND pg_catalog.oidvectortypes(procedure.proargtypes)
              = 'text, text, text, bigint, integer, text, text, text, text'
    ) <> 1 THEN
        RAISE EXCEPTION 'expected exactly one broker worker assignment function';
    END IF;

    SELECT procedure.oid, procedure.proowner, supervisor.oid
    INTO assignment_oid, owner_oid, supervisor_oid
    FROM pg_catalog.pg_proc procedure
    JOIN pg_catalog.pg_namespace namespace
      ON namespace.oid = procedure.pronamespace
    JOIN pg_catalog.pg_roles supervisor
      ON supervisor.rolname = 'sandbox_broker_supervisor'
    WHERE namespace.nspname = 'public'
      AND procedure.proname = 'sandbox_broker_assign_worker'
      AND pg_catalog.oidvectortypes(procedure.proargtypes)
          = 'text, text, text, bigint, integer, text, text, text, text';

    IF assignment_oid IS NULL THEN
        RAISE EXCEPTION 'expected broker worker assignment function is missing';
    END IF;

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
        WHERE procedure.oid = assignment_oid
          AND privilege.grantee NOT IN (owner_oid, supervisor_oid)
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM %I CASCADE',
            grantee_record.rolname
        );
    END LOOP;

    EXECUTE 'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM sandbox_broker_supervisor CASCADE';
END;
$function_acl_hardening$;

REVOKE CREATE ON SCHEMA public FROM sandbox_broker_assignment_owner;
REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER;
COMMIT;

       OR COALESCE(p_expected_artifact_sha256, '') !~ '^[0-9a-f]{64} '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$'
       OR COALESCE(p_runner_image_digest, '') !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'broker worker assignment arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET assigned_worker_id = p_worker_id,
        assigned_attempt_count = attempt_count,
        runner_image_digest = p_runner_image_digest,
        worker_assigned_at = clock_timestamp(),
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND state = 'RUNNING'
      AND lease_owner = p_supervisor_id
      AND lease_token_hash = p_lease_token_hash
      AND revision = p_expected_revision
      AND lease_expires_at > clock_timestamp()
      AND lease_deadline_at > clock_timestamp()
      AND assigned_attempt_count IS DISTINCT FROM attempt_count;

    RETURN FOUND;
END;
$assign_worker$;

ALTER FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    OWNER TO sandbox_broker_assignment_owner;

REVOKE ALL ON TABLE public.sandbox_broker_jobs
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    TO sandbox_broker_supervisor;
GRANT USAGE ON SCHEMA public TO sandbox_broker_supervisor;

-- CREATE OR REPLACE preserves old ACLs. Remove every stale grantee except
-- the dedicated NOLOGIN owner and the supervisor service role.
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC CASCADE;
DO $function_acl_hardening$
DECLARE
    assignment_oid OID;
    owner_oid OID;
    supervisor_oid OID;
    grantee_record RECORD;
BEGIN
    IF (
        SELECT count(*)
        FROM pg_catalog.pg_proc procedure
        JOIN pg_catalog.pg_namespace namespace
          ON namespace.oid = procedure.pronamespace
        WHERE namespace.nspname = 'public'
          AND procedure.proname = 'sandbox_broker_assign_worker'
          AND pg_catalog.oidvectortypes(procedure.proargtypes)
              = 'text, text, text, bigint, integer, text, text, text, text'
    ) <> 1 THEN
        RAISE EXCEPTION 'expected exactly one broker worker assignment function';
    END IF;

    SELECT procedure.oid, procedure.proowner, supervisor.oid
    INTO assignment_oid, owner_oid, supervisor_oid
    FROM pg_catalog.pg_proc procedure
    JOIN pg_catalog.pg_namespace namespace
      ON namespace.oid = procedure.pronamespace
    JOIN pg_catalog.pg_roles supervisor
      ON supervisor.rolname = 'sandbox_broker_supervisor'
    WHERE namespace.nspname = 'public'
      AND procedure.proname = 'sandbox_broker_assign_worker'
      AND pg_catalog.oidvectortypes(procedure.proargtypes)
          = 'text, text, text, bigint, integer, text, text, text, text';

    IF assignment_oid IS NULL THEN
        RAISE EXCEPTION 'expected broker worker assignment function is missing';
    END IF;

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
        WHERE procedure.oid = assignment_oid
          AND privilege.grantee NOT IN (owner_oid, supervisor_oid)
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM %I CASCADE',
            grantee_record.rolname
        );
    END LOOP;

    EXECUTE 'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM sandbox_broker_supervisor CASCADE';
END;
$function_acl_hardening$;

REVOKE CREATE ON SCHEMA public FROM sandbox_broker_assignment_owner;
REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER;
COMMIT;

       OR COALESCE(p_worker_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$'
       OR COALESCE(p_runner_image_digest, '') !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'broker worker assignment arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET assigned_worker_id = p_worker_id,
        assigned_attempt_count = attempt_count,
        runner_image_digest = p_runner_image_digest,
        worker_assigned_at = clock_timestamp(),
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND state = 'RUNNING'
      AND lease_owner = p_supervisor_id
      AND lease_token_hash = p_lease_token_hash
      AND revision = p_expected_revision
      AND lease_expires_at > clock_timestamp()
      AND lease_deadline_at > clock_timestamp()
      AND assigned_attempt_count IS DISTINCT FROM attempt_count;

    RETURN FOUND;
END;
$assign_worker$;

ALTER FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    OWNER TO sandbox_broker_assignment_owner;

REVOKE ALL ON TABLE public.sandbox_broker_jobs
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    TO sandbox_broker_supervisor;
GRANT USAGE ON SCHEMA public TO sandbox_broker_supervisor;

-- CREATE OR REPLACE preserves old ACLs. Remove every stale grantee except
-- the dedicated NOLOGIN owner and the supervisor service role.
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC CASCADE;
DO $function_acl_hardening$
DECLARE
    assignment_oid OID;
    owner_oid OID;
    supervisor_oid OID;
    grantee_record RECORD;
BEGIN
    IF (
        SELECT count(*)
        FROM pg_catalog.pg_proc procedure
        JOIN pg_catalog.pg_namespace namespace
          ON namespace.oid = procedure.pronamespace
        WHERE namespace.nspname = 'public'
          AND procedure.proname = 'sandbox_broker_assign_worker'
          AND pg_catalog.oidvectortypes(procedure.proargtypes)
              = 'text, text, text, bigint, integer, text, text, text, text'
    ) <> 1 THEN
        RAISE EXCEPTION 'expected exactly one broker worker assignment function';
    END IF;

    SELECT procedure.oid, procedure.proowner, supervisor.oid
    INTO assignment_oid, owner_oid, supervisor_oid
    FROM pg_catalog.pg_proc procedure
    JOIN pg_catalog.pg_namespace namespace
      ON namespace.oid = procedure.pronamespace
    JOIN pg_catalog.pg_roles supervisor
      ON supervisor.rolname = 'sandbox_broker_supervisor'
    WHERE namespace.nspname = 'public'
      AND procedure.proname = 'sandbox_broker_assign_worker'
      AND pg_catalog.oidvectortypes(procedure.proargtypes)
          = 'text, text, text, bigint, integer, text, text, text, text';

    IF assignment_oid IS NULL THEN
        RAISE EXCEPTION 'expected broker worker assignment function is missing';
    END IF;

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
        WHERE procedure.oid = assignment_oid
          AND privilege.grantee NOT IN (owner_oid, supervisor_oid)
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM %I CASCADE',
            grantee_record.rolname
        );
    END LOOP;

    EXECUTE 'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM sandbox_broker_supervisor CASCADE';
END;
$function_acl_hardening$;

REVOKE CREATE ON SCHEMA public FROM sandbox_broker_assignment_owner;
REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER;
COMMIT;

       OR COALESCE(p_expected_artifact_sha256, '') !~ '^[0-9a-f]{64}
        RAISE EXCEPTION 'broker worker assignment arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET assigned_worker_id = p_worker_id,
        assigned_attempt_count = attempt_count,
        runner_image_digest = p_runner_image_digest,
        worker_assigned_at = clock_timestamp(),
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND state = 'RUNNING'
      AND lease_owner = p_supervisor_id
      AND lease_token_hash = p_lease_token_hash
      AND revision = p_expected_revision
      AND attempt_count = p_expected_attempt_count
      AND tenant_id = p_expected_tenant_id
      AND artifact_sha256 = p_expected_artifact_sha256
      AND platform = 'Discord'
      AND qa_profile = 'discord-offline-v1'
      AND lease_expires_at > clock_timestamp()
      AND lease_deadline_at > clock_timestamp()
      AND assigned_attempt_count IS DISTINCT FROM attempt_count;

    RETURN FOUND;
END;
$assign_worker$;

ALTER FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    OWNER TO sandbox_broker_assignment_owner;

REVOKE ALL ON TABLE public.sandbox_broker_jobs
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    TO sandbox_broker_supervisor;
GRANT USAGE ON SCHEMA public TO sandbox_broker_supervisor;

-- CREATE OR REPLACE preserves old ACLs. Remove every stale grantee except
-- the dedicated NOLOGIN owner and the supervisor service role.
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC CASCADE;
DO $function_acl_hardening$
DECLARE
    assignment_oid OID;
    owner_oid OID;
    supervisor_oid OID;
    grantee_record RECORD;
BEGIN
    IF (
        SELECT count(*)
        FROM pg_catalog.pg_proc procedure
        JOIN pg_catalog.pg_namespace namespace
          ON namespace.oid = procedure.pronamespace
        WHERE namespace.nspname = 'public'
          AND procedure.proname = 'sandbox_broker_assign_worker'
          AND pg_catalog.oidvectortypes(procedure.proargtypes)
              = 'text, text, text, bigint, integer, text, text, text, text'
    ) <> 1 THEN
        RAISE EXCEPTION 'expected exactly one broker worker assignment function';
    END IF;

    SELECT procedure.oid, procedure.proowner, supervisor.oid
    INTO assignment_oid, owner_oid, supervisor_oid
    FROM pg_catalog.pg_proc procedure
    JOIN pg_catalog.pg_namespace namespace
      ON namespace.oid = procedure.pronamespace
    JOIN pg_catalog.pg_roles supervisor
      ON supervisor.rolname = 'sandbox_broker_supervisor'
    WHERE namespace.nspname = 'public'
      AND procedure.proname = 'sandbox_broker_assign_worker'
      AND pg_catalog.oidvectortypes(procedure.proargtypes)
          = 'text, text, text, bigint, integer, text, text, text, text';

    IF assignment_oid IS NULL THEN
        RAISE EXCEPTION 'expected broker worker assignment function is missing';
    END IF;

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
        WHERE procedure.oid = assignment_oid
          AND privilege.grantee NOT IN (owner_oid, supervisor_oid)
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM %I CASCADE',
            grantee_record.rolname
        );
    END LOOP;

    EXECUTE 'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM sandbox_broker_supervisor CASCADE';
END;
$function_acl_hardening$;

REVOKE CREATE ON SCHEMA public FROM sandbox_broker_assignment_owner;
REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER;
COMMIT;

       OR COALESCE(p_expected_artifact_sha256, '') !~ '^[0-9a-f]{64} '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$'
       OR COALESCE(p_runner_image_digest, '') !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'broker worker assignment arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET assigned_worker_id = p_worker_id,
        assigned_attempt_count = attempt_count,
        runner_image_digest = p_runner_image_digest,
        worker_assigned_at = clock_timestamp(),
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND state = 'RUNNING'
      AND lease_owner = p_supervisor_id
      AND lease_token_hash = p_lease_token_hash
      AND revision = p_expected_revision
      AND lease_expires_at > clock_timestamp()
      AND lease_deadline_at > clock_timestamp()
      AND assigned_attempt_count IS DISTINCT FROM attempt_count;

    RETURN FOUND;
END;
$assign_worker$;

ALTER FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    OWNER TO sandbox_broker_assignment_owner;

REVOKE ALL ON TABLE public.sandbox_broker_jobs
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    TO sandbox_broker_supervisor;
GRANT USAGE ON SCHEMA public TO sandbox_broker_supervisor;

-- CREATE OR REPLACE preserves old ACLs. Remove every stale grantee except
-- the dedicated NOLOGIN owner and the supervisor service role.
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC CASCADE;
DO $function_acl_hardening$
DECLARE
    assignment_oid OID;
    owner_oid OID;
    supervisor_oid OID;
    grantee_record RECORD;
BEGIN
    IF (
        SELECT count(*)
        FROM pg_catalog.pg_proc procedure
        JOIN pg_catalog.pg_namespace namespace
          ON namespace.oid = procedure.pronamespace
        WHERE namespace.nspname = 'public'
          AND procedure.proname = 'sandbox_broker_assign_worker'
          AND pg_catalog.oidvectortypes(procedure.proargtypes)
              = 'text, text, text, bigint, integer, text, text, text, text'
    ) <> 1 THEN
        RAISE EXCEPTION 'expected exactly one broker worker assignment function';
    END IF;

    SELECT procedure.oid, procedure.proowner, supervisor.oid
    INTO assignment_oid, owner_oid, supervisor_oid
    FROM pg_catalog.pg_proc procedure
    JOIN pg_catalog.pg_namespace namespace
      ON namespace.oid = procedure.pronamespace
    JOIN pg_catalog.pg_roles supervisor
      ON supervisor.rolname = 'sandbox_broker_supervisor'
    WHERE namespace.nspname = 'public'
      AND procedure.proname = 'sandbox_broker_assign_worker'
      AND pg_catalog.oidvectortypes(procedure.proargtypes)
          = 'text, text, text, bigint, integer, text, text, text, text';

    IF assignment_oid IS NULL THEN
        RAISE EXCEPTION 'expected broker worker assignment function is missing';
    END IF;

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
        WHERE procedure.oid = assignment_oid
          AND privilege.grantee NOT IN (owner_oid, supervisor_oid)
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM %I CASCADE',
            grantee_record.rolname
        );
    END LOOP;

    EXECUTE 'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM sandbox_broker_supervisor CASCADE';
END;
$function_acl_hardening$;

REVOKE CREATE ON SCHEMA public FROM sandbox_broker_assignment_owner;
REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER;
COMMIT;

       OR COALESCE(p_worker_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$'
       OR COALESCE(p_runner_image_digest, '') !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'broker worker assignment arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET assigned_worker_id = p_worker_id,
        assigned_attempt_count = attempt_count,
        runner_image_digest = p_runner_image_digest,
        worker_assigned_at = clock_timestamp(),
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND state = 'RUNNING'
      AND lease_owner = p_supervisor_id
      AND lease_token_hash = p_lease_token_hash
      AND revision = p_expected_revision
      AND lease_expires_at > clock_timestamp()
      AND lease_deadline_at > clock_timestamp()
      AND assigned_attempt_count IS DISTINCT FROM attempt_count;

    RETURN FOUND;
END;
$assign_worker$;

ALTER FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    OWNER TO sandbox_broker_assignment_owner;

REVOKE ALL ON TABLE public.sandbox_broker_jobs
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    TO sandbox_broker_supervisor;
GRANT USAGE ON SCHEMA public TO sandbox_broker_supervisor;

-- CREATE OR REPLACE preserves old ACLs. Remove every stale grantee except
-- the dedicated NOLOGIN owner and the supervisor service role.
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC CASCADE;
DO $function_acl_hardening$
DECLARE
    assignment_oid OID;
    owner_oid OID;
    supervisor_oid OID;
    grantee_record RECORD;
BEGIN
    IF (
        SELECT count(*)
        FROM pg_catalog.pg_proc procedure
        JOIN pg_catalog.pg_namespace namespace
          ON namespace.oid = procedure.pronamespace
        WHERE namespace.nspname = 'public'
          AND procedure.proname = 'sandbox_broker_assign_worker'
          AND pg_catalog.oidvectortypes(procedure.proargtypes)
              = 'text, text, text, bigint, integer, text, text, text, text'
    ) <> 1 THEN
        RAISE EXCEPTION 'expected exactly one broker worker assignment function';
    END IF;

    SELECT procedure.oid, procedure.proowner, supervisor.oid
    INTO assignment_oid, owner_oid, supervisor_oid
    FROM pg_catalog.pg_proc procedure
    JOIN pg_catalog.pg_namespace namespace
      ON namespace.oid = procedure.pronamespace
    JOIN pg_catalog.pg_roles supervisor
      ON supervisor.rolname = 'sandbox_broker_supervisor'
    WHERE namespace.nspname = 'public'
      AND procedure.proname = 'sandbox_broker_assign_worker'
      AND pg_catalog.oidvectortypes(procedure.proargtypes)
          = 'text, text, text, bigint, integer, text, text, text, text';

    IF assignment_oid IS NULL THEN
        RAISE EXCEPTION 'expected broker worker assignment function is missing';
    END IF;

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
        WHERE procedure.oid = assignment_oid
          AND privilege.grantee NOT IN (owner_oid, supervisor_oid)
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM %I CASCADE',
            grantee_record.rolname
        );
    END LOOP;

    EXECUTE 'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM sandbox_broker_supervisor CASCADE';
END;
$function_acl_hardening$;

REVOKE CREATE ON SCHEMA public FROM sandbox_broker_assignment_owner;
REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER;
COMMIT;

       OR COALESCE(p_worker_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}
        RAISE EXCEPTION 'broker worker assignment arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET assigned_worker_id = p_worker_id,
        assigned_attempt_count = attempt_count,
        runner_image_digest = p_runner_image_digest,
        worker_assigned_at = clock_timestamp(),
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND state = 'RUNNING'
      AND lease_owner = p_supervisor_id
      AND lease_token_hash = p_lease_token_hash
      AND revision = p_expected_revision
      AND attempt_count = p_expected_attempt_count
      AND tenant_id = p_expected_tenant_id
      AND artifact_sha256 = p_expected_artifact_sha256
      AND platform = 'Discord'
      AND qa_profile = 'discord-offline-v1'
      AND lease_expires_at > clock_timestamp()
      AND lease_deadline_at > clock_timestamp()
      AND assigned_attempt_count IS DISTINCT FROM attempt_count;

    RETURN FOUND;
END;
$assign_worker$;

ALTER FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    OWNER TO sandbox_broker_assignment_owner;

REVOKE ALL ON TABLE public.sandbox_broker_jobs
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    TO sandbox_broker_supervisor;
GRANT USAGE ON SCHEMA public TO sandbox_broker_supervisor;

-- CREATE OR REPLACE preserves old ACLs. Remove every stale grantee except
-- the dedicated NOLOGIN owner and the supervisor service role.
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC CASCADE;
DO $function_acl_hardening$
DECLARE
    assignment_oid OID;
    owner_oid OID;
    supervisor_oid OID;
    grantee_record RECORD;
BEGIN
    IF (
        SELECT count(*)
        FROM pg_catalog.pg_proc procedure
        JOIN pg_catalog.pg_namespace namespace
          ON namespace.oid = procedure.pronamespace
        WHERE namespace.nspname = 'public'
          AND procedure.proname = 'sandbox_broker_assign_worker'
          AND pg_catalog.oidvectortypes(procedure.proargtypes)
              = 'text, text, text, bigint, integer, text, text, text, text'
    ) <> 1 THEN
        RAISE EXCEPTION 'expected exactly one broker worker assignment function';
    END IF;

    SELECT procedure.oid, procedure.proowner, supervisor.oid
    INTO assignment_oid, owner_oid, supervisor_oid
    FROM pg_catalog.pg_proc procedure
    JOIN pg_catalog.pg_namespace namespace
      ON namespace.oid = procedure.pronamespace
    JOIN pg_catalog.pg_roles supervisor
      ON supervisor.rolname = 'sandbox_broker_supervisor'
    WHERE namespace.nspname = 'public'
      AND procedure.proname = 'sandbox_broker_assign_worker'
      AND pg_catalog.oidvectortypes(procedure.proargtypes)
          = 'text, text, text, bigint, integer, text, text, text, text';

    IF assignment_oid IS NULL THEN
        RAISE EXCEPTION 'expected broker worker assignment function is missing';
    END IF;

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
        WHERE procedure.oid = assignment_oid
          AND privilege.grantee NOT IN (owner_oid, supervisor_oid)
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM %I CASCADE',
            grantee_record.rolname
        );
    END LOOP;

    EXECUTE 'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM sandbox_broker_supervisor CASCADE';
END;
$function_acl_hardening$;

REVOKE CREATE ON SCHEMA public FROM sandbox_broker_assignment_owner;
REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER;
COMMIT;

       OR COALESCE(p_expected_artifact_sha256, '') !~ '^[0-9a-f]{64} '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$'
       OR COALESCE(p_runner_image_digest, '') !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'broker worker assignment arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET assigned_worker_id = p_worker_id,
        assigned_attempt_count = attempt_count,
        runner_image_digest = p_runner_image_digest,
        worker_assigned_at = clock_timestamp(),
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND state = 'RUNNING'
      AND lease_owner = p_supervisor_id
      AND lease_token_hash = p_lease_token_hash
      AND revision = p_expected_revision
      AND lease_expires_at > clock_timestamp()
      AND lease_deadline_at > clock_timestamp()
      AND assigned_attempt_count IS DISTINCT FROM attempt_count;

    RETURN FOUND;
END;
$assign_worker$;

ALTER FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    OWNER TO sandbox_broker_assignment_owner;

REVOKE ALL ON TABLE public.sandbox_broker_jobs
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    TO sandbox_broker_supervisor;
GRANT USAGE ON SCHEMA public TO sandbox_broker_supervisor;

-- CREATE OR REPLACE preserves old ACLs. Remove every stale grantee except
-- the dedicated NOLOGIN owner and the supervisor service role.
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC CASCADE;
DO $function_acl_hardening$
DECLARE
    assignment_oid OID;
    owner_oid OID;
    supervisor_oid OID;
    grantee_record RECORD;
BEGIN
    IF (
        SELECT count(*)
        FROM pg_catalog.pg_proc procedure
        JOIN pg_catalog.pg_namespace namespace
          ON namespace.oid = procedure.pronamespace
        WHERE namespace.nspname = 'public'
          AND procedure.proname = 'sandbox_broker_assign_worker'
          AND pg_catalog.oidvectortypes(procedure.proargtypes)
              = 'text, text, text, bigint, integer, text, text, text, text'
    ) <> 1 THEN
        RAISE EXCEPTION 'expected exactly one broker worker assignment function';
    END IF;

    SELECT procedure.oid, procedure.proowner, supervisor.oid
    INTO assignment_oid, owner_oid, supervisor_oid
    FROM pg_catalog.pg_proc procedure
    JOIN pg_catalog.pg_namespace namespace
      ON namespace.oid = procedure.pronamespace
    JOIN pg_catalog.pg_roles supervisor
      ON supervisor.rolname = 'sandbox_broker_supervisor'
    WHERE namespace.nspname = 'public'
      AND procedure.proname = 'sandbox_broker_assign_worker'
      AND pg_catalog.oidvectortypes(procedure.proargtypes)
          = 'text, text, text, bigint, integer, text, text, text, text';

    IF assignment_oid IS NULL THEN
        RAISE EXCEPTION 'expected broker worker assignment function is missing';
    END IF;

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
        WHERE procedure.oid = assignment_oid
          AND privilege.grantee NOT IN (owner_oid, supervisor_oid)
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM %I CASCADE',
            grantee_record.rolname
        );
    END LOOP;

    EXECUTE 'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM sandbox_broker_supervisor CASCADE';
END;
$function_acl_hardening$;

REVOKE CREATE ON SCHEMA public FROM sandbox_broker_assignment_owner;
REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER;
COMMIT;

       OR COALESCE(p_worker_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$'
       OR COALESCE(p_runner_image_digest, '') !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'broker worker assignment arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET assigned_worker_id = p_worker_id,
        assigned_attempt_count = attempt_count,
        runner_image_digest = p_runner_image_digest,
        worker_assigned_at = clock_timestamp(),
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND state = 'RUNNING'
      AND lease_owner = p_supervisor_id
      AND lease_token_hash = p_lease_token_hash
      AND revision = p_expected_revision
      AND lease_expires_at > clock_timestamp()
      AND lease_deadline_at > clock_timestamp()
      AND assigned_attempt_count IS DISTINCT FROM attempt_count;

    RETURN FOUND;
END;
$assign_worker$;

ALTER FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    OWNER TO sandbox_broker_assignment_owner;

REVOKE ALL ON TABLE public.sandbox_broker_jobs
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    TO sandbox_broker_supervisor;
GRANT USAGE ON SCHEMA public TO sandbox_broker_supervisor;

-- CREATE OR REPLACE preserves old ACLs. Remove every stale grantee except
-- the dedicated NOLOGIN owner and the supervisor service role.
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC CASCADE;
DO $function_acl_hardening$
DECLARE
    assignment_oid OID;
    owner_oid OID;
    supervisor_oid OID;
    grantee_record RECORD;
BEGIN
    IF (
        SELECT count(*)
        FROM pg_catalog.pg_proc procedure
        JOIN pg_catalog.pg_namespace namespace
          ON namespace.oid = procedure.pronamespace
        WHERE namespace.nspname = 'public'
          AND procedure.proname = 'sandbox_broker_assign_worker'
          AND pg_catalog.oidvectortypes(procedure.proargtypes)
              = 'text, text, text, bigint, integer, text, text, text, text'
    ) <> 1 THEN
        RAISE EXCEPTION 'expected exactly one broker worker assignment function';
    END IF;

    SELECT procedure.oid, procedure.proowner, supervisor.oid
    INTO assignment_oid, owner_oid, supervisor_oid
    FROM pg_catalog.pg_proc procedure
    JOIN pg_catalog.pg_namespace namespace
      ON namespace.oid = procedure.pronamespace
    JOIN pg_catalog.pg_roles supervisor
      ON supervisor.rolname = 'sandbox_broker_supervisor'
    WHERE namespace.nspname = 'public'
      AND procedure.proname = 'sandbox_broker_assign_worker'
      AND pg_catalog.oidvectortypes(procedure.proargtypes)
          = 'text, text, text, bigint, integer, text, text, text, text';

    IF assignment_oid IS NULL THEN
        RAISE EXCEPTION 'expected broker worker assignment function is missing';
    END IF;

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
        WHERE procedure.oid = assignment_oid
          AND privilege.grantee NOT IN (owner_oid, supervisor_oid)
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM %I CASCADE',
            grantee_record.rolname
        );
    END LOOP;

    EXECUTE 'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM sandbox_broker_supervisor CASCADE';
END;
$function_acl_hardening$;

REVOKE CREATE ON SCHEMA public FROM sandbox_broker_assignment_owner;
REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER;
COMMIT;

       OR COALESCE(p_runner_image_digest, '') !~ '^[0-9a-f]{64}
        RAISE EXCEPTION 'broker worker assignment arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET assigned_worker_id = p_worker_id,
        assigned_attempt_count = attempt_count,
        runner_image_digest = p_runner_image_digest,
        worker_assigned_at = clock_timestamp(),
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND state = 'RUNNING'
      AND lease_owner = p_supervisor_id
      AND lease_token_hash = p_lease_token_hash
      AND revision = p_expected_revision
      AND attempt_count = p_expected_attempt_count
      AND tenant_id = p_expected_tenant_id
      AND artifact_sha256 = p_expected_artifact_sha256
      AND platform = 'Discord'
      AND qa_profile = 'discord-offline-v1'
      AND lease_expires_at > clock_timestamp()
      AND lease_deadline_at > clock_timestamp()
      AND assigned_attempt_count IS DISTINCT FROM attempt_count;

    RETURN FOUND;
END;
$assign_worker$;

ALTER FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    OWNER TO sandbox_broker_assignment_owner;

REVOKE ALL ON TABLE public.sandbox_broker_jobs
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    TO sandbox_broker_supervisor;
GRANT USAGE ON SCHEMA public TO sandbox_broker_supervisor;

-- CREATE OR REPLACE preserves old ACLs. Remove every stale grantee except
-- the dedicated NOLOGIN owner and the supervisor service role.
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC CASCADE;
DO $function_acl_hardening$
DECLARE
    assignment_oid OID;
    owner_oid OID;
    supervisor_oid OID;
    grantee_record RECORD;
BEGIN
    IF (
        SELECT count(*)
        FROM pg_catalog.pg_proc procedure
        JOIN pg_catalog.pg_namespace namespace
          ON namespace.oid = procedure.pronamespace
        WHERE namespace.nspname = 'public'
          AND procedure.proname = 'sandbox_broker_assign_worker'
          AND pg_catalog.oidvectortypes(procedure.proargtypes)
              = 'text, text, text, bigint, integer, text, text, text, text'
    ) <> 1 THEN
        RAISE EXCEPTION 'expected exactly one broker worker assignment function';
    END IF;

    SELECT procedure.oid, procedure.proowner, supervisor.oid
    INTO assignment_oid, owner_oid, supervisor_oid
    FROM pg_catalog.pg_proc procedure
    JOIN pg_catalog.pg_namespace namespace
      ON namespace.oid = procedure.pronamespace
    JOIN pg_catalog.pg_roles supervisor
      ON supervisor.rolname = 'sandbox_broker_supervisor'
    WHERE namespace.nspname = 'public'
      AND procedure.proname = 'sandbox_broker_assign_worker'
      AND pg_catalog.oidvectortypes(procedure.proargtypes)
          = 'text, text, text, bigint, integer, text, text, text, text';

    IF assignment_oid IS NULL THEN
        RAISE EXCEPTION 'expected broker worker assignment function is missing';
    END IF;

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
        WHERE procedure.oid = assignment_oid
          AND privilege.grantee NOT IN (owner_oid, supervisor_oid)
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM %I CASCADE',
            grantee_record.rolname
        );
    END LOOP;

    EXECUTE 'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM sandbox_broker_supervisor CASCADE';
END;
$function_acl_hardening$;

REVOKE CREATE ON SCHEMA public FROM sandbox_broker_assignment_owner;
REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER;
COMMIT;

       OR COALESCE(p_expected_artifact_sha256, '') !~ '^[0-9a-f]{64} '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$'
       OR COALESCE(p_runner_image_digest, '') !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'broker worker assignment arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET assigned_worker_id = p_worker_id,
        assigned_attempt_count = attempt_count,
        runner_image_digest = p_runner_image_digest,
        worker_assigned_at = clock_timestamp(),
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND state = 'RUNNING'
      AND lease_owner = p_supervisor_id
      AND lease_token_hash = p_lease_token_hash
      AND revision = p_expected_revision
      AND lease_expires_at > clock_timestamp()
      AND lease_deadline_at > clock_timestamp()
      AND assigned_attempt_count IS DISTINCT FROM attempt_count;

    RETURN FOUND;
END;
$assign_worker$;

ALTER FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    OWNER TO sandbox_broker_assignment_owner;

REVOKE ALL ON TABLE public.sandbox_broker_jobs
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    TO sandbox_broker_supervisor;
GRANT USAGE ON SCHEMA public TO sandbox_broker_supervisor;

-- CREATE OR REPLACE preserves old ACLs. Remove every stale grantee except
-- the dedicated NOLOGIN owner and the supervisor service role.
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC CASCADE;
DO $function_acl_hardening$
DECLARE
    assignment_oid OID;
    owner_oid OID;
    supervisor_oid OID;
    grantee_record RECORD;
BEGIN
    IF (
        SELECT count(*)
        FROM pg_catalog.pg_proc procedure
        JOIN pg_catalog.pg_namespace namespace
          ON namespace.oid = procedure.pronamespace
        WHERE namespace.nspname = 'public'
          AND procedure.proname = 'sandbox_broker_assign_worker'
          AND pg_catalog.oidvectortypes(procedure.proargtypes)
              = 'text, text, text, bigint, integer, text, text, text, text'
    ) <> 1 THEN
        RAISE EXCEPTION 'expected exactly one broker worker assignment function';
    END IF;

    SELECT procedure.oid, procedure.proowner, supervisor.oid
    INTO assignment_oid, owner_oid, supervisor_oid
    FROM pg_catalog.pg_proc procedure
    JOIN pg_catalog.pg_namespace namespace
      ON namespace.oid = procedure.pronamespace
    JOIN pg_catalog.pg_roles supervisor
      ON supervisor.rolname = 'sandbox_broker_supervisor'
    WHERE namespace.nspname = 'public'
      AND procedure.proname = 'sandbox_broker_assign_worker'
      AND pg_catalog.oidvectortypes(procedure.proargtypes)
          = 'text, text, text, bigint, integer, text, text, text, text';

    IF assignment_oid IS NULL THEN
        RAISE EXCEPTION 'expected broker worker assignment function is missing';
    END IF;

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
        WHERE procedure.oid = assignment_oid
          AND privilege.grantee NOT IN (owner_oid, supervisor_oid)
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM %I CASCADE',
            grantee_record.rolname
        );
    END LOOP;

    EXECUTE 'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM sandbox_broker_supervisor CASCADE';
END;
$function_acl_hardening$;

REVOKE CREATE ON SCHEMA public FROM sandbox_broker_assignment_owner;
REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER;
COMMIT;

       OR COALESCE(p_worker_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$'
       OR COALESCE(p_runner_image_digest, '') !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'broker worker assignment arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET assigned_worker_id = p_worker_id,
        assigned_attempt_count = attempt_count,
        runner_image_digest = p_runner_image_digest,
        worker_assigned_at = clock_timestamp(),
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND state = 'RUNNING'
      AND lease_owner = p_supervisor_id
      AND lease_token_hash = p_lease_token_hash
      AND revision = p_expected_revision
      AND lease_expires_at > clock_timestamp()
      AND lease_deadline_at > clock_timestamp()
      AND assigned_attempt_count IS DISTINCT FROM attempt_count;

    RETURN FOUND;
END;
$assign_worker$;

ALTER FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    OWNER TO sandbox_broker_assignment_owner;

REVOKE ALL ON TABLE public.sandbox_broker_jobs
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    TO sandbox_broker_supervisor;
GRANT USAGE ON SCHEMA public TO sandbox_broker_supervisor;

-- CREATE OR REPLACE preserves old ACLs. Remove every stale grantee except
-- the dedicated NOLOGIN owner and the supervisor service role.
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC CASCADE;
DO $function_acl_hardening$
DECLARE
    assignment_oid OID;
    owner_oid OID;
    supervisor_oid OID;
    grantee_record RECORD;
BEGIN
    IF (
        SELECT count(*)
        FROM pg_catalog.pg_proc procedure
        JOIN pg_catalog.pg_namespace namespace
          ON namespace.oid = procedure.pronamespace
        WHERE namespace.nspname = 'public'
          AND procedure.proname = 'sandbox_broker_assign_worker'
          AND pg_catalog.oidvectortypes(procedure.proargtypes)
              = 'text, text, text, bigint, integer, text, text, text, text'
    ) <> 1 THEN
        RAISE EXCEPTION 'expected exactly one broker worker assignment function';
    END IF;

    SELECT procedure.oid, procedure.proowner, supervisor.oid
    INTO assignment_oid, owner_oid, supervisor_oid
    FROM pg_catalog.pg_proc procedure
    JOIN pg_catalog.pg_namespace namespace
      ON namespace.oid = procedure.pronamespace
    JOIN pg_catalog.pg_roles supervisor
      ON supervisor.rolname = 'sandbox_broker_supervisor'
    WHERE namespace.nspname = 'public'
      AND procedure.proname = 'sandbox_broker_assign_worker'
      AND pg_catalog.oidvectortypes(procedure.proargtypes)
          = 'text, text, text, bigint, integer, text, text, text, text';

    IF assignment_oid IS NULL THEN
        RAISE EXCEPTION 'expected broker worker assignment function is missing';
    END IF;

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
        WHERE procedure.oid = assignment_oid
          AND privilege.grantee NOT IN (owner_oid, supervisor_oid)
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM %I CASCADE',
            grantee_record.rolname
        );
    END LOOP;

    EXECUTE 'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM sandbox_broker_supervisor CASCADE';
END;
$function_acl_hardening$;

REVOKE CREATE ON SCHEMA public FROM sandbox_broker_assignment_owner;
REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER;
COMMIT;
 THEN
        RAISE EXCEPTION 'broker worker assignment arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET assigned_worker_id = p_worker_id,
        assigned_attempt_count = attempt_count,
        runner_image_digest = p_runner_image_digest,
        worker_assigned_at = clock_timestamp(),
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND state = 'RUNNING'
      AND lease_owner = p_supervisor_id
      AND lease_token_hash = p_lease_token_hash
      AND revision = p_expected_revision
      AND attempt_count = p_expected_attempt_count
      AND tenant_id = p_expected_tenant_id
      AND artifact_sha256 = p_expected_artifact_sha256
      AND platform = 'Discord'
      AND qa_profile = 'discord-offline-v1'
      AND lease_expires_at > clock_timestamp()
      AND lease_deadline_at > clock_timestamp()
      AND assigned_attempt_count IS DISTINCT FROM attempt_count;

    RETURN FOUND;
END;
$assign_worker$;

ALTER FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    OWNER TO sandbox_broker_assignment_owner;

REVOKE ALL ON TABLE public.sandbox_broker_jobs
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    TO sandbox_broker_supervisor;
GRANT USAGE ON SCHEMA public TO sandbox_broker_supervisor;

-- CREATE OR REPLACE preserves old ACLs. Remove every stale grantee except
-- the dedicated NOLOGIN owner and the supervisor service role.
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC CASCADE;
DO $function_acl_hardening$
DECLARE
    assignment_oid OID;
    owner_oid OID;
    supervisor_oid OID;
    grantee_record RECORD;
BEGIN
    IF (
        SELECT count(*)
        FROM pg_catalog.pg_proc procedure
        JOIN pg_catalog.pg_namespace namespace
          ON namespace.oid = procedure.pronamespace
        WHERE namespace.nspname = 'public'
          AND procedure.proname = 'sandbox_broker_assign_worker'
          AND pg_catalog.oidvectortypes(procedure.proargtypes)
              = 'text, text, text, bigint, integer, text, text, text, text'
    ) <> 1 THEN
        RAISE EXCEPTION 'expected exactly one broker worker assignment function';
    END IF;

    SELECT procedure.oid, procedure.proowner, supervisor.oid
    INTO assignment_oid, owner_oid, supervisor_oid
    FROM pg_catalog.pg_proc procedure
    JOIN pg_catalog.pg_namespace namespace
      ON namespace.oid = procedure.pronamespace
    JOIN pg_catalog.pg_roles supervisor
      ON supervisor.rolname = 'sandbox_broker_supervisor'
    WHERE namespace.nspname = 'public'
      AND procedure.proname = 'sandbox_broker_assign_worker'
      AND pg_catalog.oidvectortypes(procedure.proargtypes)
          = 'text, text, text, bigint, integer, text, text, text, text';

    IF assignment_oid IS NULL THEN
        RAISE EXCEPTION 'expected broker worker assignment function is missing';
    END IF;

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
        WHERE procedure.oid = assignment_oid
          AND privilege.grantee NOT IN (owner_oid, supervisor_oid)
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM %I CASCADE',
            grantee_record.rolname
        );
    END LOOP;

    EXECUTE 'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM sandbox_broker_supervisor CASCADE';
END;
$function_acl_hardening$;

REVOKE CREATE ON SCHEMA public FROM sandbox_broker_assignment_owner;
REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER;
COMMIT;

       OR COALESCE(p_expected_artifact_sha256, '') !~ '^[0-9a-f]{64} '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$'
       OR COALESCE(p_runner_image_digest, '') !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'broker worker assignment arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET assigned_worker_id = p_worker_id,
        assigned_attempt_count = attempt_count,
        runner_image_digest = p_runner_image_digest,
        worker_assigned_at = clock_timestamp(),
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND state = 'RUNNING'
      AND lease_owner = p_supervisor_id
      AND lease_token_hash = p_lease_token_hash
      AND revision = p_expected_revision
      AND lease_expires_at > clock_timestamp()
      AND lease_deadline_at > clock_timestamp()
      AND assigned_attempt_count IS DISTINCT FROM attempt_count;

    RETURN FOUND;
END;
$assign_worker$;

ALTER FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    OWNER TO sandbox_broker_assignment_owner;

REVOKE ALL ON TABLE public.sandbox_broker_jobs
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    TO sandbox_broker_supervisor;
GRANT USAGE ON SCHEMA public TO sandbox_broker_supervisor;

-- CREATE OR REPLACE preserves old ACLs. Remove every stale grantee except
-- the dedicated NOLOGIN owner and the supervisor service role.
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC CASCADE;
DO $function_acl_hardening$
DECLARE
    assignment_oid OID;
    owner_oid OID;
    supervisor_oid OID;
    grantee_record RECORD;
BEGIN
    IF (
        SELECT count(*)
        FROM pg_catalog.pg_proc procedure
        JOIN pg_catalog.pg_namespace namespace
          ON namespace.oid = procedure.pronamespace
        WHERE namespace.nspname = 'public'
          AND procedure.proname = 'sandbox_broker_assign_worker'
          AND pg_catalog.oidvectortypes(procedure.proargtypes)
              = 'text, text, text, bigint, integer, text, text, text, text'
    ) <> 1 THEN
        RAISE EXCEPTION 'expected exactly one broker worker assignment function';
    END IF;

    SELECT procedure.oid, procedure.proowner, supervisor.oid
    INTO assignment_oid, owner_oid, supervisor_oid
    FROM pg_catalog.pg_proc procedure
    JOIN pg_catalog.pg_namespace namespace
      ON namespace.oid = procedure.pronamespace
    JOIN pg_catalog.pg_roles supervisor
      ON supervisor.rolname = 'sandbox_broker_supervisor'
    WHERE namespace.nspname = 'public'
      AND procedure.proname = 'sandbox_broker_assign_worker'
      AND pg_catalog.oidvectortypes(procedure.proargtypes)
          = 'text, text, text, bigint, integer, text, text, text, text';

    IF assignment_oid IS NULL THEN
        RAISE EXCEPTION 'expected broker worker assignment function is missing';
    END IF;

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
        WHERE procedure.oid = assignment_oid
          AND privilege.grantee NOT IN (owner_oid, supervisor_oid)
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM %I CASCADE',
            grantee_record.rolname
        );
    END LOOP;

    EXECUTE 'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM sandbox_broker_supervisor CASCADE';
END;
$function_acl_hardening$;

REVOKE CREATE ON SCHEMA public FROM sandbox_broker_assignment_owner;
REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER;
COMMIT;

       OR COALESCE(p_worker_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$'
       OR COALESCE(p_runner_image_digest, '') !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'broker worker assignment arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET assigned_worker_id = p_worker_id,
        assigned_attempt_count = attempt_count,
        runner_image_digest = p_runner_image_digest,
        worker_assigned_at = clock_timestamp(),
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND state = 'RUNNING'
      AND lease_owner = p_supervisor_id
      AND lease_token_hash = p_lease_token_hash
      AND revision = p_expected_revision
      AND lease_expires_at > clock_timestamp()
      AND lease_deadline_at > clock_timestamp()
      AND assigned_attempt_count IS DISTINCT FROM attempt_count;

    RETURN FOUND;
END;
$assign_worker$;

ALTER FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    OWNER TO sandbox_broker_assignment_owner;

REVOKE ALL ON TABLE public.sandbox_broker_jobs
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    TO sandbox_broker_supervisor;
GRANT USAGE ON SCHEMA public TO sandbox_broker_supervisor;

-- CREATE OR REPLACE preserves old ACLs. Remove every stale grantee except
-- the dedicated NOLOGIN owner and the supervisor service role.
REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC CASCADE;
DO $function_acl_hardening$
DECLARE
    assignment_oid OID;
    owner_oid OID;
    supervisor_oid OID;
    grantee_record RECORD;
BEGIN
    IF (
        SELECT count(*)
        FROM pg_catalog.pg_proc procedure
        JOIN pg_catalog.pg_namespace namespace
          ON namespace.oid = procedure.pronamespace
        WHERE namespace.nspname = 'public'
          AND procedure.proname = 'sandbox_broker_assign_worker'
          AND pg_catalog.oidvectortypes(procedure.proargtypes)
              = 'text, text, text, bigint, integer, text, text, text, text'
    ) <> 1 THEN
        RAISE EXCEPTION 'expected exactly one broker worker assignment function';
    END IF;

    SELECT procedure.oid, procedure.proowner, supervisor.oid
    INTO assignment_oid, owner_oid, supervisor_oid
    FROM pg_catalog.pg_proc procedure
    JOIN pg_catalog.pg_namespace namespace
      ON namespace.oid = procedure.pronamespace
    JOIN pg_catalog.pg_roles supervisor
      ON supervisor.rolname = 'sandbox_broker_supervisor'
    WHERE namespace.nspname = 'public'
      AND procedure.proname = 'sandbox_broker_assign_worker'
      AND pg_catalog.oidvectortypes(procedure.proargtypes)
          = 'text, text, text, bigint, integer, text, text, text, text';

    IF assignment_oid IS NULL THEN
        RAISE EXCEPTION 'expected broker worker assignment function is missing';
    END IF;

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
        WHERE procedure.oid = assignment_oid
          AND privilege.grantee NOT IN (owner_oid, supervisor_oid)
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM %I CASCADE',
            grantee_record.rolname
        );
    END LOOP;

    EXECUTE 'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM sandbox_broker_supervisor CASCADE';
END;
$function_acl_hardening$;

REVOKE CREATE ON SCHEMA public FROM sandbox_broker_assignment_owner;
REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER;
COMMIT;
