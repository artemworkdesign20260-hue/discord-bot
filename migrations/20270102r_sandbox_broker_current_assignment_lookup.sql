-- Read-only Supervisor lookup for the complete current immutable Worker assignment.
-- Dedicated broker database only. NEVER apply to Grox production Neon.
-- This is a pre-verification snapshot, NOT an authorization to accept evidence.
BEGIN;

DO $preflight$
BEGIN
    IF to_regclass('public.sandbox_broker_jobs') IS NULL
       OR to_regclass('public.sandbox_broker_worker_assignments') IS NULL THEN
        RAISE EXCEPTION 'broker jobs and immutable Worker assignment history are required';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'sandbox_broker_cleanup_owner'
          AND NOT rolcanlogin AND NOT rolsuper AND NOT rolcreatedb
          AND NOT rolcreaterole AND NOT rolbypassrls AND NOT rolreplication
    ) THEN
        RAISE EXCEPTION 'dedicated unprivileged cleanup owner role is required';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'sandbox_broker_supervisor'
          AND NOT rolsuper AND NOT rolcreatedb
          AND NOT rolcreaterole AND NOT rolbypassrls AND NOT rolreplication
    ) THEN
        RAISE EXCEPTION 'dedicated unprivileged Supervisor role is required';
    END IF;
END;
$preflight$;

CREATE FUNCTION public.sandbox_broker_lookup_current_worker_assignment(
    p_job_id TEXT,
    p_attempt_count INTEGER,
    p_worker_id TEXT,
    p_lease_revision BIGINT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $lookup_current_assignment$
DECLARE
    assignment_snapshot JSONB;
BEGIN
    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR p_attempt_count IS NULL OR p_attempt_count < 1
       OR COALESCE(p_worker_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$'
       OR p_lease_revision IS NULL OR p_lease_revision < 1 THEN
        RAISE EXCEPTION 'current Worker assignment lookup arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT pg_catalog.jsonb_build_object(
        'job_id', assignment.job_id,
        'tenant_id', assignment.tenant_id,
        'attempt_count', assignment.attempt_count,
        'worker_id', assignment.worker_id,
        'lease_revision', assignment.lease_revision,
        'artifact_sha256', assignment.artifact_sha256,
        'platform', assignment.platform,
        'qa_profile', assignment.qa_profile,
        'runner_image_digest', assignment.runner_image_digest,
        'assigned_at', assignment.assigned_at,
        'lease_deadline_at', assignment.lease_deadline_at
    )
    INTO assignment_snapshot
    FROM public.sandbox_broker_worker_assignments AS assignment
    JOIN public.sandbox_broker_jobs AS job
      ON job.job_id = assignment.job_id
     AND job.attempt_count = assignment.attempt_count
     AND job.assigned_attempt_count = assignment.attempt_count
     AND job.assigned_worker_id = assignment.worker_id
     AND job.revision = assignment.lease_revision
     AND job.tenant_id = assignment.tenant_id
     AND job.artifact_sha256 = assignment.artifact_sha256
     AND job.platform = assignment.platform
     AND job.qa_profile = assignment.qa_profile
     AND job.runner_image_digest = assignment.runner_image_digest
     AND job.worker_assigned_at = assignment.assigned_at
     AND job.lease_deadline_at = assignment.lease_deadline_at
    WHERE assignment.job_id = p_job_id
      AND assignment.attempt_count = p_attempt_count
      AND assignment.worker_id = p_worker_id
      AND assignment.lease_revision = p_lease_revision
      AND job.state = 'RUNNING'
      AND job.lease_expires_at > clock_timestamp()
      AND job.lease_deadline_at > clock_timestamp();

    RETURN assignment_snapshot;
END;
$lookup_current_assignment$;

ALTER FUNCTION public.sandbox_broker_lookup_current_worker_assignment(
    TEXT, INTEGER, TEXT, BIGINT
) OWNER TO sandbox_broker_cleanup_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_lookup_current_worker_assignment(
    TEXT, INTEGER, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_lookup_current_worker_assignment(
    TEXT, INTEGER, TEXT, BIGINT
) TO sandbox_broker_supervisor;

DO $acl$
DECLARE
    function_oid OID;
    owner_oid OID;
    supervisor_oid OID;
    grantee RECORD;
BEGIN
    SELECT procedure.oid, procedure.proowner, supervisor.oid
    INTO function_oid, owner_oid, supervisor_oid
    FROM pg_catalog.pg_proc procedure
    JOIN pg_catalog.pg_namespace namespace ON namespace.oid = procedure.pronamespace
    JOIN pg_catalog.pg_roles supervisor ON supervisor.rolname = 'sandbox_broker_supervisor'
    WHERE namespace.nspname = 'public'
      AND procedure.proname = 'sandbox_broker_lookup_current_worker_assignment'
      AND pg_catalog.oidvectortypes(procedure.proargtypes)
          = 'text, integer, text, bigint';

    IF function_oid IS NULL
       OR owner_oid <> (SELECT oid FROM pg_catalog.pg_roles WHERE rolname = 'sandbox_broker_cleanup_owner') THEN
        RAISE EXCEPTION 'current assignment lookup function owner or signature is invalid';
    END IF;

    FOR grantee IN
        SELECT DISTINCT role.rolname
        FROM pg_catalog.pg_proc procedure
        CROSS JOIN LATERAL pg_catalog.aclexplode(
            COALESCE(procedure.proacl, pg_catalog.acldefault('f', procedure.proowner))
        ) privilege
        JOIN pg_catalog.pg_roles role ON role.oid = privilege.grantee
        WHERE procedure.oid = function_oid
          AND privilege.grantee NOT IN (owner_oid, supervisor_oid)
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.sandbox_broker_lookup_current_worker_assignment(TEXT, INTEGER, TEXT, BIGINT) FROM %I CASCADE',
            grantee.rolname
        );
    END LOOP;

    EXECUTE 'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.sandbox_broker_lookup_current_worker_assignment(TEXT, INTEGER, TEXT, BIGINT) FROM sandbox_broker_supervisor CASCADE';
END;
$acl$;

COMMIT;
