-- Durable provider resource identity and append-only observation records.
-- Apply only to the dedicated broker database after migrations 20261220f.
-- This migration does not provision cloud resources or finalize cleanup.

DO $roles$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sandbox_broker_provisioner') THEN
        CREATE ROLE sandbox_broker_provisioner NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sandbox_broker_resource_owner') THEN
        CREATE ROLE sandbox_broker_resource_owner NOLOGIN;
    END IF;
END;
$roles$;

ALTER ROLE sandbox_broker_provisioner
    NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
ALTER ROLE sandbox_broker_resource_owner
    NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;

CREATE TABLE IF NOT EXISTS public.sandbox_broker_resources (
    resource_key TEXT PRIMARY KEY
        CHECK (resource_key ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'),
    job_id TEXT NOT NULL UNIQUE
        REFERENCES public.sandbox_broker_jobs(job_id) ON DELETE RESTRICT,
    provider TEXT NOT NULL
        CHECK (provider ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'),
    account_scope TEXT NOT NULL
        CHECK (account_scope ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'),
    resource_id TEXT NOT NULL
        CHECK (resource_id ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'),
    idempotency_key TEXT NOT NULL
        CHECK (idempotency_key ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'),
    lifecycle_state TEXT NOT NULL DEFAULT 'ACTIVE'
        CHECK (lifecycle_state IN (
            'ACTIVE', 'TERMINATION_REQUESTED', 'TERMINATED_CONFIRMED',
            'ABSENT_CONFIRMED', 'UNKNOWN'
        )),
    revision BIGINT NOT NULL DEFAULT 0 CHECK (revision >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    last_verified_at TIMESTAMPTZ,
    CONSTRAINT sandbox_broker_resources_provider_identity
        UNIQUE (provider, account_scope, resource_id),
    CONSTRAINT sandbox_broker_resources_idempotency
        UNIQUE (provider, account_scope, idempotency_key),
    CONSTRAINT sandbox_broker_resources_exact_identity
        UNIQUE (resource_key, job_id, provider, account_scope, resource_id)
);

CREATE TABLE IF NOT EXISTS public.sandbox_broker_provider_observations (
    observation_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    resource_key TEXT NOT NULL,
    job_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    account_scope TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'RUNNING', 'STOPPING', 'TERMINATED', 'ABSENT', 'UNKNOWN', 'ERROR'
    )),
    observed_at TIMESTAMPTZ NOT NULL,
    received_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    authoritative BOOLEAN NOT NULL,
    provider_request_ref TEXT
        CHECK (provider_request_ref IS NULL OR
            provider_request_ref ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'),
    response_digest CHAR(64) NOT NULL
        CHECK (response_digest ~ '^[0-9a-f]{64}$'),
    adapter_version TEXT NOT NULL
        CHECK (adapter_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    verification_policy_version TEXT NOT NULL
        CHECK (verification_policy_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    CONSTRAINT sandbox_broker_provider_observations_resource_identity
        FOREIGN KEY (resource_key, job_id, provider, account_scope, resource_id)
        REFERENCES public.sandbox_broker_resources
            (resource_key, job_id, provider, account_scope, resource_id)
        ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS sandbox_broker_resources_job_state_idx
    ON public.sandbox_broker_resources (job_id, lifecycle_state, updated_at);

CREATE INDEX IF NOT EXISTS sandbox_broker_provider_observations_resource_time_idx
    ON public.sandbox_broker_provider_observations (resource_key, received_at DESC);

REVOKE ALL PRIVILEGES ON public.sandbox_broker_resources,
    public.sandbox_broker_provider_observations
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor, sandbox_broker_provisioner;

GRANT USAGE ON SCHEMA public TO sandbox_broker_resource_owner,
    sandbox_broker_provisioner, sandbox_broker_supervisor;

GRANT SELECT ON public.sandbox_broker_jobs TO sandbox_broker_resource_owner;
-- Column-level UPDATE is needed for SELECT ... FOR UPDATE row locking. The
-- NOLOGIN owner is not granted to service logins and the procedure never
-- changes job_id.
GRANT UPDATE (job_id) ON public.sandbox_broker_jobs
    TO sandbox_broker_resource_owner;
GRANT SELECT, INSERT ON public.sandbox_broker_resources
    TO sandbox_broker_resource_owner;
-- Idempotent registration locks an existing row before comparing identity.
GRANT UPDATE (resource_key) ON public.sandbox_broker_resources
    TO sandbox_broker_resource_owner;
GRANT SELECT ON public.sandbox_broker_resources TO sandbox_broker_cleanup_owner;
-- The cleanup owner locks the exact resource row while validating job state.
GRANT UPDATE (resource_key) ON public.sandbox_broker_resources
    TO sandbox_broker_cleanup_owner;
-- The cleanup owner may change only lifecycle metadata through the
-- supervisor-only compare-and-swap procedure below.
GRANT UPDATE (lifecycle_state, revision, updated_at)
    ON public.sandbox_broker_resources TO sandbox_broker_cleanup_owner;
GRANT SELECT, INSERT ON public.sandbox_broker_provider_observations
    TO sandbox_broker_cleanup_owner;
GRANT USAGE, SELECT ON SEQUENCE
    public.sandbox_broker_provider_observations_observation_id_seq
    TO sandbox_broker_cleanup_owner;

-- Registration is restricted to the trusted provisioner role. Replaying the
-- same exact identity for a job is idempotent; changing any identity field is
-- rejected. Provider IDs must originate from the trusted provider adapter.
CREATE OR REPLACE FUNCTION public.sandbox_broker_register_resource(
    p_resource_key TEXT,
    p_job_id TEXT,
    p_provider TEXT,
    p_account_scope TEXT,
    p_resource_id TEXT,
    p_idempotency_key TEXT
)
RETURNS TEXT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $register_resource$
DECLARE
    job_state TEXT;
    existing public.sandbox_broker_resources%ROWTYPE;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    SELECT state INTO job_state
    FROM public.sandbox_broker_jobs
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF job_state IS NULL OR job_state NOT IN ('STARTING', 'RUNNING') THEN
        RAISE EXCEPTION 'resource can only be registered for a starting or running job'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO public.sandbox_broker_resources (
        resource_key, job_id, provider, account_scope, resource_id, idempotency_key
    )
    VALUES (
        p_resource_key, p_job_id, p_provider, p_account_scope,
        p_resource_id, p_idempotency_key
    )
    ON CONFLICT (job_id) DO NOTHING;

    SELECT * INTO existing
    FROM public.sandbox_broker_resources
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'resource identity conflicts with another job or key'
            USING ERRCODE = '23505';
    END IF;

    IF existing.resource_key IS DISTINCT FROM p_resource_key
       OR existing.provider IS DISTINCT FROM p_provider
       OR existing.account_scope IS DISTINCT FROM p_account_scope
       OR existing.resource_id IS DISTINCT FROM p_resource_id
       OR existing.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'resource registration replay changed identity'
            USING ERRCODE = '22023';
    END IF;

    RETURN existing.resource_key;
END;
$register_resource$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_register_resource(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) OWNER TO sandbox_broker_resource_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_resource_owner;
REVOKE ALL ON FUNCTION public.sandbox_broker_register_resource(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_register_resource(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) TO sandbox_broker_provisioner;

-- Observations are append-only and may be submitted only by the supervisor.
-- Non-authoritative/stale observations are retained for audit but cannot be
-- treated as cleanup proof by a future finalizer.
CREATE OR REPLACE FUNCTION public.sandbox_broker_record_provider_observation(
    p_resource_key TEXT,
    p_job_id TEXT,
    p_provider TEXT,
    p_account_scope TEXT,
    p_resource_id TEXT,
    p_status TEXT,
    p_observed_at TIMESTAMPTZ,
    p_authoritative BOOLEAN,
    p_provider_request_ref TEXT,
    p_response_digest TEXT,
    p_adapter_version TEXT,
    p_verification_policy_version TEXT,
    p_supervisor_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_cleanup_revision BIGINT
)
RETURNS BIGINT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $record_observation$
DECLARE
    inserted_id BIGINT;
BEGIN
    IF COALESCE(p_resource_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_provider, '') !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
       OR COALESCE(p_account_scope, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_resource_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_provider_request_ref, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_response_digest, '') !~ '^[0-9a-f]{64}$'
       OR COALESCE(p_adapter_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'
       OR COALESCE(p_verification_policy_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'
       OR COALESCE(p_supervisor_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_cleanup_revision IS NULL
       OR p_expected_cleanup_revision < 1 THEN
        RAISE EXCEPTION 'provider observation arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    IF p_status IS NULL
       OR p_status NOT IN (
           'RUNNING', 'STOPPING', 'TERMINATED', 'ABSENT', 'UNKNOWN', 'ERROR'
       )
       OR p_observed_at IS NULL
       OR p_observed_at > clock_timestamp() + INTERVAL '5 seconds'
       OR p_authoritative IS NULL THEN
        RAISE EXCEPTION 'provider observation data is invalid'
            USING ERRCODE = '22023';
    END IF;

    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_supervisor', 'member'
    ) THEN
        RAISE EXCEPTION 'supervisor role required' USING ERRCODE = '42501';
    END IF;

    -- Lock order is job then resource, matching termination intent.
    PERFORM 1
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
      AND j.state = 'CLEANUP_PENDING'
      AND j.cleanup_lease_owner = p_supervisor_id
      AND j.cleanup_lease_token_hash = p_lease_token_hash
      AND j.cleanup_revision = p_expected_cleanup_revision
      AND j.cleanup_lease_expires_at > clock_timestamp()
      AND j.cleanup_lease_deadline_at > clock_timestamp()
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'live cleanup lease and exact resource identity required'
            USING ERRCODE = '22023';
    END IF;

    PERFORM 1
    FROM public.sandbox_broker_resources AS r
    WHERE r.job_id = p_job_id
      AND r.resource_key = p_resource_key
      AND r.provider = p_provider
      AND r.account_scope = p_account_scope
      AND r.resource_id = p_resource_id
      AND (
          NOT (p_authoritative AND p_status IN ('TERMINATED', 'ABSENT'))
          OR r.lifecycle_state = 'TERMINATION_REQUESTED'
      )
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'live cleanup lease and exact resource identity required'
            USING ERRCODE = '22023';
    END IF;

    -- Recheck after resource lock: the lease can expire while waiting.
    IF NOT EXISTS (
        SELECT 1
        FROM public.sandbox_broker_jobs AS j
        WHERE j.job_id = p_job_id
          AND j.state = 'CLEANUP_PENDING'
          AND j.cleanup_lease_owner = p_supervisor_id
          AND j.cleanup_lease_token_hash = p_lease_token_hash
          AND j.cleanup_revision = p_expected_cleanup_revision
          AND j.cleanup_lease_expires_at > clock_timestamp()
          AND j.cleanup_lease_deadline_at > clock_timestamp()
    ) THEN
        RAISE EXCEPTION 'live cleanup lease and exact resource identity required'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO public.sandbox_broker_provider_observations (
        resource_key, job_id, provider, account_scope, resource_id,
        status, observed_at, authoritative, provider_request_ref,
        response_digest, adapter_version, verification_policy_version
    )
    VALUES (
        p_resource_key, p_job_id, p_provider, p_account_scope, p_resource_id,
        p_status, p_observed_at, p_authoritative, p_provider_request_ref,
        p_response_digest, p_adapter_version, p_verification_policy_version
    )
    RETURNING observation_id INTO inserted_id;

    RETURN inserted_id;
END;
$record_observation$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_cleanup_owner;
ALTER FUNCTION public.sandbox_broker_record_provider_observation(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TIMESTAMPTZ, BOOLEAN,
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT
) OWNER TO sandbox_broker_cleanup_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_cleanup_owner;
REVOKE ALL ON FUNCTION public.sandbox_broker_record_provider_observation(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TIMESTAMPTZ, BOOLEAN,
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_record_provider_observation(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TIMESTAMPTZ, BOOLEAN,
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT
) TO sandbox_broker_supervisor;

-- Read-only identity lookup for the supervisor. No provider credentials or
-- arbitrary resource lookup are exposed; the job must still be cleanup-pending.
-- Remove the earlier unfenced lookup signature during an upgrade.
DROP FUNCTION IF EXISTS public.sandbox_broker_get_cleanup_resource(TEXT);

CREATE OR REPLACE FUNCTION public.sandbox_broker_get_cleanup_resource(
    p_job_id TEXT,
    p_supervisor_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_cleanup_revision BIGINT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $get_cleanup_resource$
DECLARE
    resource_record JSONB;
BEGIN
    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_supervisor_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_cleanup_revision IS NULL
       OR p_expected_cleanup_revision < 1 THEN
        RAISE EXCEPTION 'cleanup resource lease arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_supervisor', 'member'
    ) THEN
        RAISE EXCEPTION 'supervisor role required' USING ERRCODE = '42501';
    END IF;

    -- Lock job before resource, matching termination intent and observation
    -- writes. Resource identity is visible only to the current lease owner.
    PERFORM 1
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
      AND j.state = 'CLEANUP_PENDING'
      AND j.cleanup_lease_owner = p_supervisor_id
      AND j.cleanup_lease_token_hash = p_lease_token_hash
      AND j.cleanup_revision = p_expected_cleanup_revision
      AND j.cleanup_lease_expires_at > clock_timestamp()
      AND j.cleanup_lease_deadline_at > clock_timestamp()
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'live cleanup lease required'
            USING ERRCODE = '22023';
    END IF;

    SELECT pg_catalog.jsonb_build_object(
        'resource_key', r.resource_key,
        'job_id', r.job_id,
        'provider', r.provider,
        'account_scope', r.account_scope,
        'resource_id', r.resource_id,
        'idempotency_key', r.idempotency_key,
        'lifecycle_state', r.lifecycle_state,
        'revision', r.revision,
        'created_at', r.created_at,
        'updated_at', r.updated_at,
        'last_verified_at', r.last_verified_at
    )
    INTO resource_record
    FROM public.sandbox_broker_resources AS r
    WHERE r.job_id = p_job_id
    FOR SHARE;

    IF resource_record IS NULL THEN
        RAISE EXCEPTION 'cleanup resource not found for pending job'
            USING ERRCODE = '22023';
    END IF;

    -- Recheck after the resource lock in case the lease expired while waiting.
    IF NOT EXISTS (
        SELECT 1
        FROM public.sandbox_broker_jobs AS j
        WHERE j.job_id = p_job_id
          AND j.state = 'CLEANUP_PENDING'
          AND j.cleanup_lease_owner = p_supervisor_id
          AND j.cleanup_lease_token_hash = p_lease_token_hash
          AND j.cleanup_revision = p_expected_cleanup_revision
          AND j.cleanup_lease_expires_at > clock_timestamp()
          AND j.cleanup_lease_deadline_at > clock_timestamp()
    ) THEN
        RAISE EXCEPTION 'live cleanup lease required'
            USING ERRCODE = '22023';
    END IF;

    RETURN resource_record;
END;
$get_cleanup_resource$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_cleanup_owner;
ALTER FUNCTION public.sandbox_broker_get_cleanup_resource(
    TEXT, TEXT, TEXT, BIGINT
) OWNER TO sandbox_broker_cleanup_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_cleanup_owner;
REVOKE ALL ON FUNCTION public.sandbox_broker_get_cleanup_resource(
    TEXT, TEXT, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_get_cleanup_resource(
    TEXT, TEXT, TEXT, BIGINT
) TO sandbox_broker_supervisor;

-- Record intent before asking a provider to terminate a runtime. This is a
-- compare-and-swap fenced by both resource revision and the supervisor's live
-- cleanup lease. A true result records intent only, never provider proof.
CREATE OR REPLACE FUNCTION public.sandbox_broker_request_resource_termination(
    p_job_id TEXT,
    p_resource_key TEXT,
    p_expected_resource_revision BIGINT,
    p_supervisor_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_cleanup_revision BIGINT
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $request_resource_termination$
DECLARE
    locked_job_id TEXT;
BEGIN
    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_resource_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_supervisor_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_resource_revision IS NULL
       OR p_expected_resource_revision < 0
       OR p_expected_cleanup_revision IS NULL
       OR p_expected_cleanup_revision < 1 THEN
        RAISE EXCEPTION 'resource termination request arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_supervisor', 'member'
    ) THEN
        RAISE EXCEPTION 'supervisor role required' USING ERRCODE = '42501';
    END IF;

    -- Lock the job first so a concurrent finalizer, retry release, or lease
    -- reclaim cannot race the provider termination request.
    SELECT j.job_id INTO locked_job_id
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
      AND j.state = 'CLEANUP_PENDING'
      AND j.cleanup_lease_owner = p_supervisor_id
      AND j.cleanup_lease_token_hash = p_lease_token_hash
      AND j.cleanup_revision = p_expected_cleanup_revision
      AND j.cleanup_lease_expires_at > clock_timestamp()
      AND j.cleanup_lease_deadline_at > clock_timestamp()
    FOR UPDATE OF j;

    IF NOT FOUND THEN
        RETURN FALSE;
    END IF;

    UPDATE public.sandbox_broker_resources AS r
    SET lifecycle_state = 'TERMINATION_REQUESTED',
        revision = r.revision + 1,
        updated_at = clock_timestamp()
    WHERE r.job_id = p_job_id
      AND r.resource_key = p_resource_key
      AND r.revision = p_expected_resource_revision
      AND r.lifecycle_state IN ('ACTIVE', 'UNKNOWN');

    RETURN FOUND;
END;
$request_resource_termination$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_cleanup_owner;
ALTER FUNCTION public.sandbox_broker_request_resource_termination(
    TEXT, TEXT, BIGINT, TEXT, TEXT, BIGINT
) OWNER TO sandbox_broker_cleanup_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_cleanup_owner;
REVOKE ALL ON FUNCTION public.sandbox_broker_request_resource_termination(
    TEXT, TEXT, BIGINT, TEXT, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_request_resource_termination(
    TEXT, TEXT, BIGINT, TEXT, TEXT, BIGINT
) TO sandbox_broker_supervisor;

       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}        session_user, 'sandbox_broker_supervisor', 'member'
    ) THEN
        RAISE EXCEPTION 'supervisor role required' USING ERRCODE = '42501';
    END IF;

    -- Lock the job first, then the resource, matching termination intent.
    -- Separate statements make the lock order explicit rather than depending
    -- on the planner's join order.
    PERFORM 1
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
      AND j.state = 'CLEANUP_PENDING'
      AND j.cleanup_lease_owner = p_supervisor_id
      AND j.cleanup_lease_token_hash = p_lease_token_hash
      AND j.cleanup_revision = p_expected_cleanup_revision
      AND j.cleanup_lease_expires_at > clock_timestamp()
      AND j.cleanup_lease_deadline_at > clock_timestamp()
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'live cleanup lease and exact resource identity required'
            USING ERRCODE = '22023';
    END IF;

    PERFORM 1
    FROM public.sandbox_broker_resources AS r
    WHERE r.job_id = p_job_id
      AND r.resource_key = p_resource_key
      AND r.provider = p_provider
      AND r.account_scope = p_account_scope
      AND r.resource_id = p_resource_id
      AND (
          NOT (p_authoritative AND p_status IN ('TERMINATED', 'ABSENT'))
          OR r.lifecycle_state = 'TERMINATION_REQUESTED'
      )
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'live cleanup lease and exact resource identity required'
            USING ERRCODE = '22023';
    END IF;

    -- Recheck after acquiring the resource lock: the lease may have expired
    -- while this transaction waited for that lock.
    IF NOT EXISTS (
        SELECT 1
        FROM public.sandbox_broker_jobs AS j
        WHERE j.job_id = p_job_id
          AND j.state = 'CLEANUP_PENDING'
          AND j.cleanup_lease_owner = p_supervisor_id
          AND j.cleanup_lease_token_hash = p_lease_token_hash
          AND j.cleanup_revision = p_expected_cleanup_revision
          AND j.cleanup_lease_expires_at > clock_timestamp()
          AND j.cleanup_lease_deadline_at > clock_timestamp()
    ) THEN
        RAISE EXCEPTION 'live cleanup lease and exact resource identity required'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO public.sandbox_broker_provider_observations (
        resource_key, job_id, provider, account_scope, resource_id,
        status, observed_at, authoritative, provider_request_ref,
        response_digest, adapter_version, verification_policy_version
    )
    VALUES (
        p_resource_key, p_job_id, p_provider, p_account_scope, p_resource_id,
        p_status, p_observed_at, p_authoritative, p_provider_request_ref,
        p_response_digest, p_adapter_version, p_verification_policy_version
    )
    RETURNING observation_id INTO inserted_id;

    RETURN inserted_id;
END;
$record_observation$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_cleanup_owner;
ALTER FUNCTION public.sandbox_broker_record_provider_observation(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TIMESTAMPTZ, BOOLEAN,
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT
) OWNER TO sandbox_broker_cleanup_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_cleanup_owner;
REVOKE ALL ON FUNCTION public.sandbox_broker_record_provider_observation(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TIMESTAMPTZ, BOOLEAN,
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_record_provider_observation(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TIMESTAMPTZ, BOOLEAN,
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT
) TO sandbox_broker_supervisor;

-- Read-only identity lookup for the supervisor. No provider credentials or
-- arbitrary resource lookup are exposed; the job must still be cleanup-pending.
-- Remove the earlier unfenced lookup signature during an upgrade.
DROP FUNCTION IF EXISTS public.sandbox_broker_get_cleanup_resource(TEXT);

CREATE OR REPLACE FUNCTION public.sandbox_broker_get_cleanup_resource(
    p_job_id TEXT,
    p_supervisor_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_cleanup_revision BIGINT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $get_cleanup_resource$
DECLARE
    resource_record JSONB;
BEGIN
    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_supervisor_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_cleanup_revision IS NULL
       OR p_expected_cleanup_revision < 1 THEN
        RAISE EXCEPTION 'cleanup resource lease arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_supervisor', 'member'
    ) THEN
        RAISE EXCEPTION 'supervisor role required' USING ERRCODE = '42501';
    END IF;

    -- Lock job before resource, matching termination intent and observation
    -- writes. Resource identity is visible only to the current lease owner.
    PERFORM 1
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
      AND j.state = 'CLEANUP_PENDING'
      AND j.cleanup_lease_owner = p_supervisor_id
      AND j.cleanup_lease_token_hash = p_lease_token_hash
      AND j.cleanup_revision = p_expected_cleanup_revision
      AND j.cleanup_lease_expires_at > clock_timestamp()
      AND j.cleanup_lease_deadline_at > clock_timestamp()
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'live cleanup lease required'
            USING ERRCODE = '22023';
    END IF;

    SELECT pg_catalog.jsonb_build_object(
        'resource_key', r.resource_key,
        'job_id', r.job_id,
        'provider', r.provider,
        'account_scope', r.account_scope,
        'resource_id', r.resource_id,
        'idempotency_key', r.idempotency_key,
        'lifecycle_state', r.lifecycle_state,
        'revision', r.revision,
        'created_at', r.created_at,
        'updated_at', r.updated_at,
        'last_verified_at', r.last_verified_at
    )
    INTO resource_record
    FROM public.sandbox_broker_resources AS r
    WHERE r.job_id = p_job_id
    FOR SHARE;

    IF resource_record IS NULL THEN
        RAISE EXCEPTION 'cleanup resource not found for pending job'
            USING ERRCODE = '22023';
    END IF;

    -- Recheck after the resource lock in case the lease expired while waiting.
    IF NOT EXISTS (
        SELECT 1
        FROM public.sandbox_broker_jobs AS j
        WHERE j.job_id = p_job_id
          AND j.state = 'CLEANUP_PENDING'
          AND j.cleanup_lease_owner = p_supervisor_id
          AND j.cleanup_lease_token_hash = p_lease_token_hash
          AND j.cleanup_revision = p_expected_cleanup_revision
          AND j.cleanup_lease_expires_at > clock_timestamp()
          AND j.cleanup_lease_deadline_at > clock_timestamp()
    ) THEN
        RAISE EXCEPTION 'live cleanup lease required'
            USING ERRCODE = '22023';
    END IF;

    RETURN resource_record;
END;
$get_cleanup_resource$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_cleanup_owner;
ALTER FUNCTION public.sandbox_broker_get_cleanup_resource(
    TEXT, TEXT, TEXT, BIGINT
) OWNER TO sandbox_broker_cleanup_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_cleanup_owner;
REVOKE ALL ON FUNCTION public.sandbox_broker_get_cleanup_resource(
    TEXT, TEXT, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_get_cleanup_resource(
    TEXT, TEXT, TEXT, BIGINT
) TO sandbox_broker_supervisor;

-- Record intent before asking a provider to terminate a runtime. This is a
-- compare-and-swap fenced by both resource revision and the supervisor's live
-- cleanup lease. A true result records intent only, never provider proof.
CREATE OR REPLACE FUNCTION public.sandbox_broker_request_resource_termination(
    p_job_id TEXT,
    p_resource_key TEXT,
    p_expected_resource_revision BIGINT,
    p_supervisor_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_cleanup_revision BIGINT
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $request_resource_termination$
DECLARE
    locked_job_id TEXT;
BEGIN
    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_resource_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_supervisor_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_resource_revision IS NULL
       OR p_expected_resource_revision < 0
       OR p_expected_cleanup_revision IS NULL
       OR p_expected_cleanup_revision < 1 THEN
        RAISE EXCEPTION 'resource termination request arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_supervisor', 'member'
    ) THEN
        RAISE EXCEPTION 'supervisor role required' USING ERRCODE = '42501';
    END IF;

    -- Lock the job first so a concurrent finalizer, retry release, or lease
    -- reclaim cannot race the provider termination request.
    SELECT j.job_id INTO locked_job_id
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
      AND j.state = 'CLEANUP_PENDING'
      AND j.cleanup_lease_owner = p_supervisor_id
      AND j.cleanup_lease_token_hash = p_lease_token_hash
      AND j.cleanup_revision = p_expected_cleanup_revision
      AND j.cleanup_lease_expires_at > clock_timestamp()
      AND j.cleanup_lease_deadline_at > clock_timestamp()
    FOR UPDATE OF j;

    IF NOT FOUND THEN
        RETURN FALSE;
    END IF;

    UPDATE public.sandbox_broker_resources AS r
    SET lifecycle_state = 'TERMINATION_REQUESTED',
        revision = r.revision + 1,
        updated_at = clock_timestamp()
    WHERE r.job_id = p_job_id
      AND r.resource_key = p_resource_key
      AND r.revision = p_expected_resource_revision
      AND r.lifecycle_state IN ('ACTIVE', 'UNKNOWN');

    RETURN FOUND;
END;
$request_resource_termination$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_cleanup_owner;
ALTER FUNCTION public.sandbox_broker_request_resource_termination(
    TEXT, TEXT, BIGINT, TEXT, TEXT, BIGINT
) OWNER TO sandbox_broker_cleanup_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_cleanup_owner;
REVOKE ALL ON FUNCTION public.sandbox_broker_request_resource_termination(
    TEXT, TEXT, BIGINT, TEXT, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_request_resource_termination(
    TEXT, TEXT, BIGINT, TEXT, TEXT, BIGINT
) TO sandbox_broker_supervisor;

       OR p_expected_cleanup_revision IS NULL
       OR p_expected_cleanup_revision < 1 THEN
        RAISE EXCEPTION 'provider observation lease arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    -- Enforce the provider status vocabulary and reject implausibly future
    -- timestamps at the trusted persistence boundary, not only in Python.
    IF p_status IS NULL
       OR p_status NOT IN (
           'RUNNING', 'STOPPING', 'TERMINATED', 'ABSENT', 'UNKNOWN', 'ERROR'
       )
       OR p_observed_at IS NULL
       OR p_observed_at > clock_timestamp() + INTERVAL '5 seconds'
       OR p_authoritative IS NULL THEN
        RAISE EXCEPTION 'provider observation data is invalid'
            USING ERRCODE = '22023';
    END IF;

    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_supervisor', 'member'
    ) THEN
        RAISE EXCEPTION 'supervisor role required' USING ERRCODE = '42501';
    END IF;

    -- Lock the job first, then the resource, matching termination intent.
    -- Separate statements make the lock order explicit rather than depending
    -- on the planner's join order.
    PERFORM 1
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
      AND j.state = 'CLEANUP_PENDING'
      AND j.cleanup_lease_owner = p_supervisor_id
      AND j.cleanup_lease_token_hash = p_lease_token_hash
      AND j.cleanup_revision = p_expected_cleanup_revision
      AND j.cleanup_lease_expires_at > clock_timestamp()
      AND j.cleanup_lease_deadline_at > clock_timestamp()
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'live cleanup lease and exact resource identity required'
            USING ERRCODE = '22023';
    END IF;

    PERFORM 1
    FROM public.sandbox_broker_resources AS r
    WHERE r.job_id = p_job_id
      AND r.resource_key = p_resource_key
      AND r.provider = p_provider
      AND r.account_scope = p_account_scope
      AND r.resource_id = p_resource_id
      AND (
          NOT (p_authoritative AND p_status IN ('TERMINATED', 'ABSENT'))
          OR r.lifecycle_state = 'TERMINATION_REQUESTED'
      )
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'live cleanup lease and exact resource identity required'
            USING ERRCODE = '22023';
    END IF;

    -- Recheck after acquiring the resource lock: the lease may have expired
    -- while this transaction waited for that lock.
    IF NOT EXISTS (
        SELECT 1
        FROM public.sandbox_broker_jobs AS j
        WHERE j.job_id = p_job_id
          AND j.state = 'CLEANUP_PENDING'
          AND j.cleanup_lease_owner = p_supervisor_id
          AND j.cleanup_lease_token_hash = p_lease_token_hash
          AND j.cleanup_revision = p_expected_cleanup_revision
          AND j.cleanup_lease_expires_at > clock_timestamp()
          AND j.cleanup_lease_deadline_at > clock_timestamp()
    ) THEN
        RAISE EXCEPTION 'live cleanup lease and exact resource identity required'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO public.sandbox_broker_provider_observations (
        resource_key, job_id, provider, account_scope, resource_id,
        status, observed_at, authoritative, provider_request_ref,
        response_digest, adapter_version, verification_policy_version
    )
    VALUES (
        p_resource_key, p_job_id, p_provider, p_account_scope, p_resource_id,
        p_status, p_observed_at, p_authoritative, p_provider_request_ref,
        p_response_digest, p_adapter_version, p_verification_policy_version
    )
    RETURNING observation_id INTO inserted_id;

    RETURN inserted_id;
END;
$record_observation$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_cleanup_owner;
ALTER FUNCTION public.sandbox_broker_record_provider_observation(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TIMESTAMPTZ, BOOLEAN,
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT
) OWNER TO sandbox_broker_cleanup_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_cleanup_owner;
REVOKE ALL ON FUNCTION public.sandbox_broker_record_provider_observation(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TIMESTAMPTZ, BOOLEAN,
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_record_provider_observation(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TIMESTAMPTZ, BOOLEAN,
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT
) TO sandbox_broker_supervisor;

-- Read-only identity lookup for the supervisor. No provider credentials or
-- arbitrary resource lookup are exposed; the job must still be cleanup-pending.
-- Remove the earlier unfenced lookup signature during an upgrade.
DROP FUNCTION IF EXISTS public.sandbox_broker_get_cleanup_resource(TEXT);

CREATE OR REPLACE FUNCTION public.sandbox_broker_get_cleanup_resource(
    p_job_id TEXT,
    p_supervisor_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_cleanup_revision BIGINT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $get_cleanup_resource$
DECLARE
    resource_record JSONB;
BEGIN
    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_supervisor_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_cleanup_revision IS NULL
       OR p_expected_cleanup_revision < 1 THEN
        RAISE EXCEPTION 'cleanup resource lease arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_supervisor', 'member'
    ) THEN
        RAISE EXCEPTION 'supervisor role required' USING ERRCODE = '42501';
    END IF;

    -- Lock job before resource, matching termination intent and observation
    -- writes. Resource identity is visible only to the current lease owner.
    PERFORM 1
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
      AND j.state = 'CLEANUP_PENDING'
      AND j.cleanup_lease_owner = p_supervisor_id
      AND j.cleanup_lease_token_hash = p_lease_token_hash
      AND j.cleanup_revision = p_expected_cleanup_revision
      AND j.cleanup_lease_expires_at > clock_timestamp()
      AND j.cleanup_lease_deadline_at > clock_timestamp()
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'live cleanup lease required'
            USING ERRCODE = '22023';
    END IF;

    SELECT pg_catalog.jsonb_build_object(
        'resource_key', r.resource_key,
        'job_id', r.job_id,
        'provider', r.provider,
        'account_scope', r.account_scope,
        'resource_id', r.resource_id,
        'idempotency_key', r.idempotency_key,
        'lifecycle_state', r.lifecycle_state,
        'revision', r.revision,
        'created_at', r.created_at,
        'updated_at', r.updated_at,
        'last_verified_at', r.last_verified_at
    )
    INTO resource_record
    FROM public.sandbox_broker_resources AS r
    WHERE r.job_id = p_job_id
    FOR SHARE;

    IF resource_record IS NULL THEN
        RAISE EXCEPTION 'cleanup resource not found for pending job'
            USING ERRCODE = '22023';
    END IF;

    -- Recheck after the resource lock in case the lease expired while waiting.
    IF NOT EXISTS (
        SELECT 1
        FROM public.sandbox_broker_jobs AS j
        WHERE j.job_id = p_job_id
          AND j.state = 'CLEANUP_PENDING'
          AND j.cleanup_lease_owner = p_supervisor_id
          AND j.cleanup_lease_token_hash = p_lease_token_hash
          AND j.cleanup_revision = p_expected_cleanup_revision
          AND j.cleanup_lease_expires_at > clock_timestamp()
          AND j.cleanup_lease_deadline_at > clock_timestamp()
    ) THEN
        RAISE EXCEPTION 'live cleanup lease required'
            USING ERRCODE = '22023';
    END IF;

    RETURN resource_record;
END;
$get_cleanup_resource$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_cleanup_owner;
ALTER FUNCTION public.sandbox_broker_get_cleanup_resource(
    TEXT, TEXT, TEXT, BIGINT
) OWNER TO sandbox_broker_cleanup_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_cleanup_owner;
REVOKE ALL ON FUNCTION public.sandbox_broker_get_cleanup_resource(
    TEXT, TEXT, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_get_cleanup_resource(
    TEXT, TEXT, TEXT, BIGINT
) TO sandbox_broker_supervisor;

-- Record intent before asking a provider to terminate a runtime. This is a
-- compare-and-swap fenced by both resource revision and the supervisor's live
-- cleanup lease. A true result records intent only, never provider proof.
CREATE OR REPLACE FUNCTION public.sandbox_broker_request_resource_termination(
    p_job_id TEXT,
    p_resource_key TEXT,
    p_expected_resource_revision BIGINT,
    p_supervisor_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_cleanup_revision BIGINT
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $request_resource_termination$
DECLARE
    locked_job_id TEXT;
BEGIN
    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_resource_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_supervisor_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_resource_revision IS NULL
       OR p_expected_resource_revision < 0
       OR p_expected_cleanup_revision IS NULL
       OR p_expected_cleanup_revision < 1 THEN
        RAISE EXCEPTION 'resource termination request arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_supervisor', 'member'
    ) THEN
        RAISE EXCEPTION 'supervisor role required' USING ERRCODE = '42501';
    END IF;

    -- Lock the job first so a concurrent finalizer, retry release, or lease
    -- reclaim cannot race the provider termination request.
    SELECT j.job_id INTO locked_job_id
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
      AND j.state = 'CLEANUP_PENDING'
      AND j.cleanup_lease_owner = p_supervisor_id
      AND j.cleanup_lease_token_hash = p_lease_token_hash
      AND j.cleanup_revision = p_expected_cleanup_revision
      AND j.cleanup_lease_expires_at > clock_timestamp()
      AND j.cleanup_lease_deadline_at > clock_timestamp()
    FOR UPDATE OF j;

    IF NOT FOUND THEN
        RETURN FALSE;
    END IF;

    UPDATE public.sandbox_broker_resources AS r
    SET lifecycle_state = 'TERMINATION_REQUESTED',
        revision = r.revision + 1,
        updated_at = clock_timestamp()
    WHERE r.job_id = p_job_id
      AND r.resource_key = p_resource_key
      AND r.revision = p_expected_resource_revision
      AND r.lifecycle_state IN ('ACTIVE', 'UNKNOWN');

    RETURN FOUND;
END;
$request_resource_termination$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_cleanup_owner;
ALTER FUNCTION public.sandbox_broker_request_resource_termination(
    TEXT, TEXT, BIGINT, TEXT, TEXT, BIGINT
) OWNER TO sandbox_broker_cleanup_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_cleanup_owner;
REVOKE ALL ON FUNCTION public.sandbox_broker_request_resource_termination(
    TEXT, TEXT, BIGINT, TEXT, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_request_resource_termination(
    TEXT, TEXT, BIGINT, TEXT, TEXT, BIGINT
) TO sandbox_broker_supervisor;
