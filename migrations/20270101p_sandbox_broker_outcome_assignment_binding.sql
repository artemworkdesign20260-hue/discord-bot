-- Bind every recorded execution outcome to the exact immutable Worker assignment.
-- Dedicated broker database only. NEVER apply to Grox production Neon.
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
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_class relation
        WHERE relation.oid = 'public.sandbox_broker_worker_assignments'::regclass
          AND (relation.relkind <> 'r' OR relation.relrowsecurity)
    ) THEN
        RAISE EXCEPTION 'Worker assignment history must be a plain table without RLS';
    END IF;
END;
$preflight$;

-- SECURITY DEFINER outcome function needs read-only access to the immutable
-- assignment ledger. Runtime API/Worker roles receive no direct table grants.
REVOKE ALL ON TABLE public.sandbox_broker_worker_assignments
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
GRANT SELECT ON TABLE public.sandbox_broker_worker_assignments
    TO sandbox_broker_cleanup_owner;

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

    -- Boolean arguments are not authenticated Worker evidence. Until the
    -- signed Worker receipt is durably verified and bound to this exact
    -- assignment, even a provisional PASSED candidate is forbidden.
    IF p_result_status = 'PASSED' THEN
        RAISE EXCEPTION 'PASSED outcome requires authenticated Worker receipt integration'
            USING ERRCODE = '55000';
    END IF;

    -- The job UPDATE locks the current job tuple. The immutable ledger lookup
    -- binds this outcome to that same attempt, lease revision, Worker, tenant,
    -- artifact and runner image. Missing/stale assignments fail closed.
    UPDATE public.sandbox_broker_jobs AS job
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
        revision = job.revision + 1,
        updated_at = clock_timestamp()
    WHERE job.job_id = p_job_id
      AND job.state = 'RUNNING'
      AND job.lease_owner = p_supervisor_id
      AND job.lease_token_hash = p_lease_token_hash
      AND job.revision = p_expected_revision
      AND job.artifact_sha256 = p_artifact_sha256
      AND job.lease_expires_at > clock_timestamp()
      AND job.lease_deadline_at > clock_timestamp()
      AND job.assigned_worker_id IS NOT NULL
      AND job.assigned_attempt_count = job.attempt_count
      AND EXISTS (
          SELECT 1
          FROM public.sandbox_broker_worker_assignments AS assignment
          WHERE assignment.job_id = job.job_id
            AND assignment.attempt_count = job.attempt_count
            AND assignment.worker_id = job.assigned_worker_id
            AND assignment.lease_revision = p_expected_revision
            AND assignment.tenant_id = job.tenant_id
            AND assignment.artifact_sha256 = job.artifact_sha256
            AND assignment.platform = job.platform
            AND assignment.qa_profile = job.qa_profile
            AND assignment.runner_image_digest = job.runner_image_digest
            AND assignment.lease_deadline_at = job.lease_deadline_at
            AND assignment.assigned_at = job.worker_assigned_at
      );

    RETURN FOUND;
END;
$record_outcome$;

ALTER FUNCTION public.sandbox_broker_record_outcome(
    TEXT, TEXT, TEXT, BIGINT, TEXT, TEXT, BOOLEAN, BOOLEAN, BOOLEAN
) OWNER TO sandbox_broker_cleanup_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_record_outcome(
    TEXT, TEXT, TEXT, BIGINT, TEXT, TEXT, BOOLEAN, BOOLEAN, BOOLEAN
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_record_outcome(
    TEXT, TEXT, TEXT, BIGINT, TEXT, TEXT, BOOLEAN, BOOLEAN, BOOLEAN
) TO sandbox_broker_supervisor;

-- CREATE OR REPLACE preserves prior ACLs. Strip every unexpected grantee and
-- remove the Supervisor's ability to delegate this narrowly scoped function.
DO $outcome_function_acl_hardening$
DECLARE
    outcome_oid OID;
    owner_oid OID;
    supervisor_oid OID;
    grantee_record RECORD;
BEGIN
    SELECT procedure.oid, procedure.proowner, supervisor.oid
    INTO outcome_oid, owner_oid, supervisor_oid
    FROM pg_catalog.pg_proc procedure
    JOIN pg_catalog.pg_namespace namespace
      ON namespace.oid = procedure.pronamespace
    JOIN pg_catalog.pg_roles supervisor
      ON supervisor.rolname = 'sandbox_broker_supervisor'
    WHERE namespace.nspname = 'public'
      AND procedure.proname = 'sandbox_broker_record_outcome'
      AND pg_catalog.oidvectortypes(procedure.proargtypes)
          = 'text, text, text, bigint, text, text, boolean, boolean, boolean';

    IF outcome_oid IS NULL OR owner_oid <> (
        SELECT oid FROM pg_catalog.pg_roles
        WHERE rolname = 'sandbox_broker_cleanup_owner'
    ) OR supervisor_oid IS NULL THEN
        RAISE EXCEPTION 'outcome function owner, signature, or Supervisor role is invalid';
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
        WHERE procedure.oid = outcome_oid
          AND privilege.grantee NOT IN (owner_oid, supervisor_oid)
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.sandbox_broker_record_outcome(TEXT, TEXT, TEXT, BIGINT, TEXT, TEXT, BOOLEAN, BOOLEAN, BOOLEAN) FROM %I CASCADE',
            grantee_record.rolname
        );
    END LOOP;

    EXECUTE 'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.sandbox_broker_record_outcome(TEXT, TEXT, TEXT, BIGINT, TEXT, TEXT, BOOLEAN, BOOLEAN, BOOLEAN) FROM sandbox_broker_supervisor CASCADE';
END;
$outcome_function_acl_hardening$;

COMMIT;
