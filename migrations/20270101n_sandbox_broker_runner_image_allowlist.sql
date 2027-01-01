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
GRANT SELECT ON public.sandbox_broker_runner_image_allowlist
    TO sandbox_broker_assignment_owner;

COMMENT ON TABLE public.sandbox_broker_runner_image_allowlist IS
    'Operator-managed runner image admission list. A digest identifies bytes but does not prove isolation.';

CREATE OR REPLACE FUNCTION public.sandbox_broker_enforce_runner_image_allowlist()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $enforce_runner_image$
BEGIN
    IF NEW.assigned_worker_id IS NOT NULL
       AND (
           NEW.assigned_worker_id IS DISTINCT FROM OLD.assigned_worker_id
           OR NEW.runner_image_digest IS DISTINCT FROM OLD.runner_image_digest
           OR NEW.platform IS DISTINCT FROM OLD.platform
           OR NEW.qa_profile IS DISTINCT FROM OLD.qa_profile
       ) THEN
        IF NOT EXISTS (
            SELECT 1
            FROM public.sandbox_broker_runner_image_allowlist AS approved
            WHERE approved.platform = NEW.platform
              AND approved.qa_profile = NEW.qa_profile
              AND approved.image_digest = NEW.runner_image_digest
              AND approved.approved_at <= clock_timestamp()
              AND approved.revoked_at IS NULL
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
    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127} public.sandbox_broker_runner_image_allowlist
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_enforce_runner_image_allowlist()
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;

DROP TRIGGER IF EXISTS sandbox_broker_runner_image_allowlist_guard
    ON public.sandbox_broker_jobs;
CREATE TRIGGER sandbox_broker_runner_image_allowlist_guard
BEFORE UPDATE
ON public.sandbox_broker_jobs
FOR EACH ROW
EXECUTE FUNCTION public.sandbox_broker_enforce_runner_image_allowlist();

REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER;
REVOKE sandbox_broker_runner_image_owner FROM CURRENT_USER;
COMMIT;

       OR COALESCE(p_supervisor_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127} public.sandbox_broker_runner_image_allowlist
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_enforce_runner_image_allowlist()
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;

DROP TRIGGER IF EXISTS sandbox_broker_runner_image_allowlist_guard
    ON public.sandbox_broker_jobs;
CREATE TRIGGER sandbox_broker_runner_image_allowlist_guard
BEFORE UPDATE
ON public.sandbox_broker_jobs
FOR EACH ROW
EXECUTE FUNCTION public.sandbox_broker_enforce_runner_image_allowlist();

REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER;
REVOKE sandbox_broker_runner_image_owner FROM CURRENT_USER;
COMMIT;

       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64} public.sandbox_broker_runner_image_allowlist
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_enforce_runner_image_allowlist()
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;

DROP TRIGGER IF EXISTS sandbox_broker_runner_image_allowlist_guard
    ON public.sandbox_broker_jobs;
CREATE TRIGGER sandbox_broker_runner_image_allowlist_guard
BEFORE UPDATE
ON public.sandbox_broker_jobs
FOR EACH ROW
EXECUTE FUNCTION public.sandbox_broker_enforce_runner_image_allowlist();

REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER;
REVOKE sandbox_broker_runner_image_owner FROM CURRENT_USER;
COMMIT;

       OR p_expected_revision IS NULL OR p_expected_revision < 1
       OR p_expected_attempt_count IS NULL OR p_expected_attempt_count < 1
       OR COALESCE(p_expected_tenant_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127} public.sandbox_broker_runner_image_allowlist
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_enforce_runner_image_allowlist()
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;

DROP TRIGGER IF EXISTS sandbox_broker_runner_image_allowlist_guard
    ON public.sandbox_broker_jobs;
CREATE TRIGGER sandbox_broker_runner_image_allowlist_guard
BEFORE UPDATE
ON public.sandbox_broker_jobs
FOR EACH ROW
EXECUTE FUNCTION public.sandbox_broker_enforce_runner_image_allowlist();

REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER;
REVOKE sandbox_broker_runner_image_owner FROM CURRENT_USER;
COMMIT;

       OR COALESCE(p_expected_artifact_sha256, '') !~ '^[0-9a-f]{64} public.sandbox_broker_runner_image_allowlist
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_enforce_runner_image_allowlist()
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;

DROP TRIGGER IF EXISTS sandbox_broker_runner_image_allowlist_guard
    ON public.sandbox_broker_jobs;
CREATE TRIGGER sandbox_broker_runner_image_allowlist_guard
BEFORE UPDATE
ON public.sandbox_broker_jobs
FOR EACH ROW
EXECUTE FUNCTION public.sandbox_broker_enforce_runner_image_allowlist();

REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER;
REVOKE sandbox_broker_runner_image_owner FROM CURRENT_USER;
COMMIT;

       OR COALESCE(p_worker_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127} public.sandbox_broker_runner_image_allowlist
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_enforce_runner_image_allowlist()
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;

DROP TRIGGER IF EXISTS sandbox_broker_runner_image_allowlist_guard
    ON public.sandbox_broker_jobs;
CREATE TRIGGER sandbox_broker_runner_image_allowlist_guard
BEFORE UPDATE
ON public.sandbox_broker_jobs
FOR EACH ROW
EXECUTE FUNCTION public.sandbox_broker_enforce_runner_image_allowlist();

REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER;
REVOKE sandbox_broker_runner_image_owner FROM CURRENT_USER;
COMMIT;

       OR COALESCE(p_runner_image_digest, '') !~ '^[0-9a-f]{64} public.sandbox_broker_runner_image_allowlist
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_enforce_runner_image_allowlist()
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;

DROP TRIGGER IF EXISTS sandbox_broker_runner_image_allowlist_guard
    ON public.sandbox_broker_jobs;
CREATE TRIGGER sandbox_broker_runner_image_allowlist_guard
BEFORE UPDATE
ON public.sandbox_broker_jobs
FOR EACH ROW
EXECUTE FUNCTION public.sandbox_broker_enforce_runner_image_allowlist();

REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER;
REVOKE sandbox_broker_runner_image_owner FROM CURRENT_USER;
COMMIT;
 THEN
        RAISE EXCEPTION 'broker worker launch authorization arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    RETURN EXISTS (
        SELECT 1
        FROM public.sandbox_broker_jobs AS job
        JOIN public.sandbox_broker_runner_image_allowlist AS approved
          ON approved.platform = job.platform
         AND approved.qa_profile = job.qa_profile
         AND approved.image_digest = job.runner_image_digest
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
          AND approved.approved_at <= clock_timestamp()
          AND approved.revoked_at IS NULL
    );
END;
$worker_launch_authorized$;

ALTER FUNCTION public.sandbox_broker_worker_launch_is_authorized(
    TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT
) OWNER TO sandbox_broker_assignment_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_worker_launch_is_authorized(
    TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_worker_launch_is_authorized(
    TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT
) TO sandbox_broker_supervisor;

REVOKE ALL ON TABLE public.sandbox_broker_runner_image_allowlist
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_enforce_runner_image_allowlist()
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;

DROP TRIGGER IF EXISTS sandbox_broker_runner_image_allowlist_guard
    ON public.sandbox_broker_jobs;
CREATE TRIGGER sandbox_broker_runner_image_allowlist_guard
BEFORE UPDATE
ON public.sandbox_broker_jobs
FOR EACH ROW
EXECUTE FUNCTION public.sandbox_broker_enforce_runner_image_allowlist();

REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER;
REVOKE sandbox_broker_runner_image_owner FROM CURRENT_USER;
COMMIT;
