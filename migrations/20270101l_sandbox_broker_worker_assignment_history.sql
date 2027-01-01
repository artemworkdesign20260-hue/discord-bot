-- Preserve an immutable audit record for every worker assignment attempt.
-- Dedicated broker database only. NEVER apply to Grox production Neon.
-- This records identity; it does not launch or attest a Worker.
BEGIN;

DO $preflight$
BEGIN
    IF to_regclass('public.sandbox_broker_jobs') IS NULL THEN
        RAISE EXCEPTION 'dedicated sandbox_broker_jobs base table is required';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'sandbox_broker_assignment_owner'
          AND NOT rolcanlogin AND NOT rolsuper AND NOT rolcreatedb
          AND NOT rolcreaterole AND NOT rolbypassrls AND NOT rolreplication
    ) THEN
        RAISE EXCEPTION 'dedicated unprivileged assignment owner role is required';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'sandbox_broker_supervisor'
          AND NOT rolsuper AND NOT rolcreatedb
          AND NOT rolcreaterole AND NOT rolbypassrls AND NOT rolreplication
    ) THEN
        RAISE EXCEPTION 'dedicated unprivileged supervisor role is required';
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
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_class relation
        WHERE relation.oid = 'public.sandbox_broker_jobs'::regclass
          AND relation.relrowsecurity
    ) THEN
        RAISE EXCEPTION 'sandbox_broker_jobs RLS requires a separately reviewed assignment policy';
    END IF;
END;
$preflight$;

CREATE TABLE IF NOT EXISTS public.sandbox_broker_worker_assignments (
    job_id TEXT NOT NULL
        REFERENCES public.sandbox_broker_jobs(job_id) ON DELETE RESTRICT,
    tenant_id TEXT NOT NULL
        CHECK (tenant_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'),
    attempt_count INTEGER NOT NULL CHECK (attempt_count >= 1),
    worker_id TEXT NOT NULL UNIQUE
        CHECK (worker_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$'),
    lease_revision BIGINT NOT NULL CHECK (lease_revision >= 1),
    artifact_sha256 CHAR(64) NOT NULL
        CHECK (artifact_sha256 ~ '^[0-9a-f]{64}$'),
    platform TEXT NOT NULL CHECK (platform = 'Discord'),
    qa_profile TEXT NOT NULL CHECK (qa_profile = 'discord-offline-v1'),
    runner_image_digest CHAR(64) NOT NULL
        CHECK (runner_image_digest ~ '^[0-9a-f]{64}$'),
    assigned_at TIMESTAMPTZ NOT NULL,
    lease_deadline_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (job_id, attempt_count),
    CHECK (assigned_at <= lease_deadline_at)
);

COMMENT ON TABLE public.sandbox_broker_worker_assignments IS
    'Immutable assignment history. Runner image digest is an identity, not an allowlist or proof of isolation.';

DO $history_shape$
DECLARE
    required_column TEXT;
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_class relation
        WHERE relation.oid = 'public.sandbox_broker_worker_assignments'::regclass
          AND (relation.relkind <> 'r' OR relation.relrowsecurity)
    ) THEN
        RAISE EXCEPTION 'worker assignment history must be a plain table without RLS';
    END IF;

    SELECT required.column_name INTO required_column
    FROM unnest(ARRAY[
        'job_id', 'tenant_id', 'attempt_count', 'worker_id', 'lease_revision',
        'artifact_sha256', 'platform', 'qa_profile', 'runner_image_digest',
        'assigned_at', 'lease_deadline_at'
    ]) AS required(column_name)
    WHERE NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_attribute attribute
        WHERE attribute.attrelid = 'public.sandbox_broker_worker_assignments'::regclass
          AND attribute.attname = required.column_name
          AND attribute.attnum > 0 AND NOT attribute.attisdropped
    )
    LIMIT 1;

    IF required_column IS NOT NULL THEN
        RAISE EXCEPTION 'worker assignment history is missing required column: %', required_column;
    END IF;
END;
$history_shape$;

REVOKE ALL ON TABLE public.sandbox_broker_worker_assignments
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;

-- Clear any stale direct grants on this new table. The table owner retains
-- ownership; the function owner receives INSERT only, never UPDATE or DELETE.
DO $history_acl$
DECLARE
    table_owner_oid OID;
    grantee_record RECORD;
BEGIN
    SELECT relation.relowner INTO table_owner_oid
    FROM pg_catalog.pg_class relation
    WHERE relation.oid = 'public.sandbox_broker_worker_assignments'::regclass;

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
        WHERE relation.oid = 'public.sandbox_broker_worker_assignments'::regclass
          AND privilege.grantee <> table_owner_oid
          AND role.rolname <> 'sandbox_broker_assignment_owner'
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON TABLE public.sandbox_broker_worker_assignments FROM %I CASCADE',
            grantee_record.rolname
        );
    END LOOP;
END;
$history_acl$;

GRANT USAGE ON SCHEMA public TO sandbox_broker_assignment_owner;
GRANT INSERT ON public.sandbox_broker_worker_assignments
    TO sandbox_broker_assignment_owner;

-- The prior assignment migration granted table-wide SELECT/UPDATE on jobs.
-- Narrow the SECURITY DEFINER owner to only the columns needed by this
-- assignment transaction; it must not read payloads or mutate job lifecycle.
REVOKE ALL ON TABLE public.sandbox_broker_jobs
    FROM sandbox_broker_assignment_owner;
GRANT SELECT (
    job_id, state, lease_owner, lease_token_hash, revision, attempt_count,
    tenant_id, artifact_sha256, platform, qa_profile, lease_expires_at,
    lease_deadline_at, assigned_worker_id, assigned_attempt_count,
    runner_image_digest, worker_assigned_at
) ON public.sandbox_broker_jobs TO sandbox_broker_assignment_owner;
GRANT UPDATE (
    assigned_worker_id, assigned_attempt_count, runner_image_digest,
    worker_assigned_at, updated_at
) ON public.sandbox_broker_jobs TO sandbox_broker_assignment_owner;

-- Replace the previous assignment body with one atomic update + immutable
-- history insert. The row update locks and validates the exact current lease.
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
DECLARE
    assigned_row RECORD;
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
      AND assigned_attempt_count IS DISTINCT FROM attempt_count
    RETURNING
        job_id, tenant_id, attempt_count, revision, artifact_sha256,
        platform, qa_profile, runner_image_digest, worker_assigned_at,
        lease_deadline_at
    INTO assigned_row;

    IF NOT FOUND THEN
        RETURN FALSE;
    END IF;

    INSERT INTO public.sandbox_broker_worker_assignments (
        job_id, tenant_id, attempt_count, worker_id, lease_revision,
        artifact_sha256, platform, qa_profile, runner_image_digest,
        assigned_at, lease_deadline_at
    )
    VALUES (
        assigned_row.job_id, assigned_row.tenant_id, assigned_row.attempt_count,
        p_worker_id, assigned_row.revision, assigned_row.artifact_sha256,
        assigned_row.platform, assigned_row.qa_profile, assigned_row.runner_image_digest,
        assigned_row.worker_assigned_at, assigned_row.lease_deadline_at
    );

    RETURN TRUE;
END;
$assign_worker$;

-- Temporary membership lets the migration role transfer function ownership.
-- It is revoked before commit; runtime roles are never members of this owner role.
GRANT sandbox_broker_assignment_owner TO CURRENT_USER;
GRANT USAGE ON SCHEMA public TO sandbox_broker_assignment_owner;
-- CREATE is temporary and needed to transfer ownership of the trigger function.
GRANT CREATE ON SCHEMA public TO sandbox_broker_assignment_owner;

-- Enforce append-only history even against accidental owner-level DML.
-- Runtime roles already lack table access; this trigger adds a second guard.
CREATE OR REPLACE FUNCTION public.sandbox_broker_reject_worker_assignment_history_mutation()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $immutable_history$
BEGIN
    RAISE EXCEPTION 'worker assignment history is append-only'
        USING ERRCODE = '55000';
END;
$immutable_history$;

ALTER FUNCTION public.sandbox_broker_reject_worker_assignment_history_mutation()
    OWNER TO sandbox_broker_assignment_owner;
REVOKE ALL ON FUNCTION public.sandbox_broker_reject_worker_assignment_history_mutation()
    FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_reject_worker_assignment_history_mutation()
    TO CURRENT_USER;

DROP TRIGGER IF EXISTS sandbox_broker_worker_assignments_no_update_delete
    ON public.sandbox_broker_worker_assignments;
CREATE TRIGGER sandbox_broker_worker_assignments_no_update_delete
    BEFORE UPDATE OR DELETE ON public.sandbox_broker_worker_assignments
    FOR EACH ROW
    EXECUTE FUNCTION public.sandbox_broker_reject_worker_assignment_history_mutation();

DROP TRIGGER IF EXISTS sandbox_broker_worker_assignments_no_truncate
    ON public.sandbox_broker_worker_assignments;
CREATE TRIGGER sandbox_broker_worker_assignments_no_truncate
    BEFORE TRUNCATE ON public.sandbox_broker_worker_assignments
    FOR EACH STATEMENT
    EXECUTE FUNCTION public.sandbox_broker_reject_worker_assignment_history_mutation();

REVOKE EXECUTE ON FUNCTION public.sandbox_broker_reject_worker_assignment_history_mutation()
    FROM CURRENT_USER;

ALTER FUNCTION public.sandbox_broker_assign_worker(
    TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT
) OWNER TO sandbox_broker_assignment_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_assign_worker(
    TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;

DO $function_acl$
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

    IF assignment_oid IS NULL OR owner_oid <> (
        SELECT oid FROM pg_catalog.pg_roles
        WHERE rolname = 'sandbox_broker_assignment_owner'
    ) THEN
        RAISE EXCEPTION 'worker assignment function owner or signature is invalid';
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
    EXECUTE 'GRANT EXECUTE ON FUNCTION public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, TEXT, TEXT, TEXT) TO sandbox_broker_supervisor';
END;
$function_acl$;

REVOKE CREATE ON SCHEMA public FROM sandbox_broker_assignment_owner;
REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER;
COMMIT;
