-- Enforce an operator-approved runner image digest at the database boundary.
-- Dedicated broker database only. NEVER apply to Grox production Neon.
-- This is an admission control, not proof that the image is isolated or safe.
BEGIN;

DO $preflight$
BEGIN
    IF to_regclass('public.sandbox_broker_jobs') IS NULL
       OR to_regclass('public.sandbox_broker_worker_assignments') IS NULL THEN
        RAISE EXCEPTION 'dedicated broker job and assignment history tables are required';
    END IF;
    IF EXISTS (
        SELECT 1 FROM unnest(ARRAY[
            'sandbox_broker_api', 'sandbox_broker_worker', 'sandbox_broker_supervisor'
        ]) AS required(role_name)
        WHERE NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_roles AS runtime_role
            WHERE runtime_role.rolname = required.role_name
        )
    ) THEN
        RAISE EXCEPTION 'dedicated broker runtime roles are required';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname IN ('sandbox_broker_api', 'sandbox_broker_worker', 'sandbox_broker_supervisor')
          AND (
              rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls OR rolreplication
              OR (rolname = 'sandbox_broker_worker' AND rolcanlogin)
          )
    ) THEN
        RAISE EXCEPTION 'broker runtime roles have unsafe attributes';
    END IF;
    IF EXISTS (
        SELECT 1
        FROM pg_catalog.pg_auth_members membership
        JOIN pg_catalog.pg_roles AS member_role
          ON member_role.oid IN (membership.roleid, membership.member)
        WHERE member_role.rolname IN (
            'sandbox_broker_api', 'sandbox_broker_worker', 'sandbox_broker_supervisor'
        )
    ) THEN
        RAISE EXCEPTION 'broker runtime roles must not participate in role memberships';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'sandbox_broker_assignment_owner'
          AND NOT rolcanlogin AND NOT rolsuper AND NOT rolcreatedb
          AND NOT rolcreaterole AND NOT rolbypassrls AND NOT rolreplication
    ) THEN
        RAISE EXCEPTION 'dedicated unprivileged assignment owner role is required';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_auth_members membership
        WHERE membership.roleid = (
            SELECT oid FROM pg_catalog.pg_roles
            WHERE rolname = 'sandbox_broker_assignment_owner'
        ) OR membership.member = (
            SELECT oid FROM pg_catalog.pg_roles
            WHERE rolname = 'sandbox_broker_assignment_owner'
        )
    ) THEN
        RAISE EXCEPTION 'sandbox_broker_assignment_owner must not participate in role memberships';
    END IF;
END;
$preflight$;

DO $allowlist_owner$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'sandbox_broker_runner_image_owner'
    ) THEN
        CREATE ROLE sandbox_broker_runner_image_owner NOLOGIN;
    END IF;
END;
$allowlist_owner$;

DO $allowlist_owner_preflight$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'sandbox_broker_runner_image_owner'
          AND (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole
               OR rolbypassrls OR rolreplication)
    ) THEN
        RAISE EXCEPTION 'runner image allowlist owner role has unsafe attributes';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_auth_members membership
        WHERE membership.roleid = (
            SELECT oid FROM pg_catalog.pg_roles
            WHERE rolname = 'sandbox_broker_runner_image_owner'
        ) OR membership.member = (
            SELECT oid FROM pg_catalog.pg_roles
            WHERE rolname = 'sandbox_broker_runner_image_owner'
        )
    ) THEN
        RAISE EXCEPTION 'sandbox_broker_runner_image_owner must not participate in role memberships';
    END IF;
END;
$allowlist_owner_preflight$;

GRANT sandbox_broker_assignment_owner TO CURRENT_USER;
GRANT sandbox_broker_runner_image_owner TO CURRENT_USER;

CREATE TABLE IF NOT EXISTS public.sandbox_broker_runner_image_allowlist (
    platform TEXT NOT NULL CHECK (platform = 'Discord'),
    qa_profile TEXT NOT NULL CHECK (qa_profile = 'discord-offline-v1'),
    image_digest CHAR(64) NOT NULL CHECK (image_digest ~ '^[0-9a-f]{64}$'),
    approved_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    revoked_at TIMESTAMPTZ,
    PRIMARY KEY (platform, qa_profile, image_digest),
    CHECK (revoked_at IS NULL OR revoked_at >= approved_at)
);

ALTER TABLE public.sandbox_broker_runner_image_allowlist
    OWNER TO sandbox_broker_runner_image_owner;
-- The allowlist owner exposes a narrowly scoped locking predicate.
-- Assignment code receives EXECUTE only, never direct allowlist table access.
GRANT USAGE ON SCHEMA public TO sandbox_broker_runner_image_owner;
GRANT CREATE ON SCHEMA public TO sandbox_broker_runner_image_owner;

CREATE OR REPLACE FUNCTION public.sandbox_broker_runner_image_is_approved_for_assignment(
    p_platform TEXT,
    p_qa_profile TEXT,
    p_image_digest TEXT
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $approved_image_lock$
DECLARE
    approved_at TIMESTAMPTZ;
    revoked_at TIMESTAMPTZ;
BEGIN
    SELECT approved.approved_at, approved.revoked_at
    INTO approved_at, revoked_at
    FROM public.sandbox_broker_runner_image_allowlist AS approved
    WHERE approved.platform = p_platform
      AND approved.qa_profile = p_qa_profile
      AND approved.image_digest = p_image_digest
    FOR SHARE;

    RETURN FOUND
       AND approved_at <= clock_timestamp()
       AND revoked_at IS NULL;
END;
$approved_image_lock$;

ALTER FUNCTION public.sandbox_broker_runner_image_is_approved_for_assignment(
    TEXT, TEXT, TEXT
) OWNER TO sandbox_broker_runner_image_owner;
REVOKE ALL ON FUNCTION public.sandbox_broker_runner_image_is_approved_for_assignment(
    TEXT, TEXT, TEXT
) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_runner_image_is_approved_for_assignment(
    TEXT, TEXT, TEXT
) TO sandbox_broker_assignment_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_runner_image_owner;
-- The trigger and launch SECURITY DEFINER functions are owned by this role.
-- Grant schema CREATE only for the ownership transfers, then revoke it below.
GRANT CREATE ON SCHEMA public TO sandbox_broker_assignment_owner;

COMMENT ON TABLE public.sandbox_broker_runner_image_allowlist IS
    'Operator-managed runner image admission list. A digest identifies bytes but does not prove isolation.';

CREATE OR REPLACE FUNCTION public.sandbox_broker_enforce_runner_image_allowlist()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $enforce_runner_image$
BEGIN
    IF OLD.assigned_worker_id IS NOT NULL
       AND NEW.assigned_worker_id IS NULL THEN
        RAISE EXCEPTION 'an existing worker assignment cannot be cleared'
            USING ERRCODE = '23514';
    END IF;

    IF OLD.assigned_worker_id IS NOT NULL
       AND NEW.assigned_attempt_count IS DISTINCT FROM OLD.assigned_attempt_count
       AND NEW.assigned_worker_id IS NOT DISTINCT FROM OLD.assigned_worker_id THEN
        RAISE EXCEPTION 'a new attempt requires a new worker identity'
            USING ERRCODE = '23514';
    END IF;

    IF NEW.assigned_worker_id IS NOT NULL
       AND (
           NEW.assigned_worker_id IS DISTINCT FROM OLD.assigned_worker_id
           OR NEW.assigned_attempt_count IS DISTINCT FROM OLD.assigned_attempt_count
           OR NEW.runner_image_digest IS DISTINCT FROM OLD.runner_image_digest
           OR NEW.platform IS DISTINCT FROM OLD.platform
           OR NEW.qa_profile IS DISTINCT FROM OLD.qa_profile
       ) THEN
        IF NEW.assigned_attempt_count IS DISTINCT FROM NEW.attempt_count THEN
            RAISE EXCEPTION 'worker assignment must bind the current job attempt'
                USING ERRCODE = '23514';
        END IF;

        -- Serialize assignment against operator revocation. A concurrent
        -- revoke either commits first (and this check fails) or waits until
        -- this assignment transaction commits; it cannot slip between the
        -- allowlist check and the assignment write.
        IF NOT public.sandbox_broker_runner_image_is_approved_for_assignment(
            NEW.platform, NEW.qa_profile, NEW.runner_image_digest
        ) THEN
            RAISE EXCEPTION 'runner image digest is not approved for this platform and QA profile'
                USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END;
$enforce_runner_image$;

ALTER FUNCTION public.sandbox_broker_enforce_runner_image_allowlist()
    OWNER TO sandbox_broker_assignment_owner;

-- Re-check the current allowlist and lease immediately before a future launch.
-- Assignment-time approval alone is insufficient because an image can be revoked.
CREATE OR REPLACE FUNCTION public.sandbox_broker_worker_launch_is_authorized(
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
AS $worker_launch_authorized$
BEGIN
    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(p_supervisor_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 1
       OR p_expected_attempt_count IS NULL OR p_expected_attempt_count < 1
       OR COALESCE(p_expected_tenant_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(p_expected_artifact_sha256, '') !~ '^[0-9a-f]{64}$'
       OR COALESCE(p_worker_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$'
       OR COALESCE(p_runner_image_digest, '') !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'broker worker launch authorization arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    RETURN EXISTS (
        SELECT 1
        FROM public.sandbox_broker_jobs AS job
        WHERE job.job_id = p_job_id
          AND job.state = 'RUNNING'
          AND job.lease_owner = p_supervisor_id
          AND job.lease_token_hash = p_lease_token_hash
          AND job.revision = p_expected_revision
          AND job.attempt_count = p_expected_attempt_count
          AND job.assigned_attempt_count = p_expected_attempt_count
          AND job.assigned_worker_id = p_worker_id
          AND job.tenant_id = p_expected_tenant_id
          AND job.artifact_sha256 = p_expected_artifact_sha256
          AND job.platform = 'Discord'
          AND job.qa_profile = 'discord-offline-v1'
          AND job.runner_image_digest = p_runner_image_digest
          AND job.lease_expires_at > clock_timestamp()
          AND job.lease_deadline_at > clock_timestamp()
          AND public.sandbox_broker_runner_image_is_approved_for_assignment(
              job.platform, job.qa_profile, job.runner_image_digest
          )
    );
END;
$worker_launch_authorized$;

ALTER FUNCTION public.sandbox_broker_worker_launch_is_authorized(
    TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT
) OWNER TO sandbox_broker_assignment_owner;

REVOKE ALL ON TABLE public.sandbox_broker_runner_image_allowlist
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_enforce_runner_image_allowlist()
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_worker_launch_is_authorized(
    TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_worker_launch_is_authorized(
    TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT
) TO sandbox_broker_supervisor;

-- Harden the complete ACL, including any nonstandard grants left by an
-- earlier/manual definition. Only the NOLOGIN owner and Supervisor may execute.
DO $launch_function_acl_hardening$
DECLARE
    launch_oid OID;
    owner_oid OID;
    supervisor_oid OID;
    grantee_record RECORD;
BEGIN
    SELECT procedure.oid, procedure.proowner, supervisor.oid
    INTO launch_oid, owner_oid, supervisor_oid
    FROM pg_catalog.pg_proc procedure
    JOIN pg_catalog.pg_namespace namespace
      ON namespace.oid = procedure.pronamespace
    JOIN pg_catalog.pg_roles supervisor
      ON supervisor.rolname = 'sandbox_broker_supervisor'
    WHERE namespace.nspname = 'public'
      AND procedure.proname = 'sandbox_broker_worker_launch_is_authorized'
      AND pg_catalog.oidvectortypes(procedure.proargtypes)
          = 'text, text, text, bigint, integer, text, text, text, text';

    IF launch_oid IS NULL OR owner_oid IS NULL OR supervisor_oid IS NULL THEN
        RAISE EXCEPTION 'expected broker worker launch authorization function is missing';
    END IF;

    REVOKE ALL ON FUNCTION public.sandbox_broker_worker_launch_is_authorized(
        TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT
    ) FROM PUBLIC CASCADE;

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
        WHERE procedure.oid = launch_oid
          AND privilege.grantee NOT IN (owner_oid, supervisor_oid)
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.sandbox_broker_worker_launch_is_authorized(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM %I CASCADE',
            grantee_record.rolname
        );
    END LOOP;

    EXECUTE 'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.sandbox_broker_worker_launch_is_authorized(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) FROM sandbox_broker_supervisor CASCADE';
END;
$launch_function_acl_hardening$;

DROP TRIGGER IF EXISTS sandbox_broker_runner_image_allowlist_guard
    ON public.sandbox_broker_jobs;
CREATE TRIGGER sandbox_broker_runner_image_allowlist_guard
BEFORE UPDATE
ON public.sandbox_broker_jobs
FOR EACH ROW
EXECUTE FUNCTION public.sandbox_broker_enforce_runner_image_allowlist();

REVOKE CREATE ON SCHEMA public FROM sandbox_broker_assignment_owner;
REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER;
REVOKE sandbox_broker_runner_image_owner FROM CURRENT_USER;
COMMIT;
