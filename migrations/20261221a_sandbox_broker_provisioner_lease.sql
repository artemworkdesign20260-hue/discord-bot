-- Durable Provisioner leases for sandbox provisioning intents.
-- Apply after 20261220h_sandbox_broker_provisioning_intent.sql.
-- This migration does not call a provider or create cloud resources.

DO $roles$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'sandbox_broker_provisioner_owner'
    ) THEN
        CREATE ROLE sandbox_broker_provisioner_owner NOLOGIN;
    END IF;
END;
$roles$;

ALTER ROLE sandbox_broker_provisioner_owner
    NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;

ALTER TABLE public.sandbox_broker_provisioning_intents
    ADD COLUMN IF NOT EXISTS attempt_count INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS attempt_limit INTEGER NOT NULL DEFAULT 10,
    ADD COLUMN IF NOT EXISTS next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    ADD COLUMN IF NOT EXISTS lease_owner TEXT,
    ADD COLUMN IF NOT EXISTS lease_token_hash CHAR(64),
    ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS lease_deadline_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS last_attempt_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS last_error_code TEXT,
    ADD COLUMN IF NOT EXISTS manual_review_required BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE public.sandbox_broker_provisioning_intents
    DROP CONSTRAINT IF EXISTS sandbox_broker_provisioning_attempt_count_check;
ALTER TABLE public.sandbox_broker_provisioning_intents
    DROP CONSTRAINT IF EXISTS sandbox_broker_provisioning_attempt_limit_check;
ALTER TABLE public.sandbox_broker_provisioning_intents
    DROP CONSTRAINT IF EXISTS sandbox_broker_provisioning_lease_shape_check;
ALTER TABLE public.sandbox_broker_provisioning_intents
    ADD CONSTRAINT sandbox_broker_provisioning_attempt_count_check
        CHECK (attempt_count >= 0),
    ADD CONSTRAINT sandbox_broker_provisioning_attempt_limit_check
        CHECK (attempt_limit BETWEEN 1 AND 50),
    ADD CONSTRAINT sandbox_broker_provisioning_lease_shape_check CHECK (
        (lease_owner IS NULL AND lease_token_hash IS NULL
         AND lease_expires_at IS NULL AND lease_deadline_at IS NULL)
        OR
        (lease_owner IS NOT NULL
         AND lease_owner ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
         AND lease_token_hash IS NOT NULL
         AND lease_token_hash ~ '^[0-9a-f]{64}$'
         AND lease_expires_at IS NOT NULL
         AND lease_deadline_at IS NOT NULL
         AND lease_deadline_at >= lease_expires_at)
    );

CREATE INDEX IF NOT EXISTS sandbox_broker_provisioning_due_idx
    ON public.sandbox_broker_provisioning_intents
        (next_attempt_at, lease_expires_at, intent_key)
    WHERE lifecycle_state IN ('INTENT_RECORDED', 'CREATE_REQUESTED')
      AND manual_review_required = FALSE;

GRANT USAGE ON SCHEMA public TO sandbox_broker_provisioner_owner;
GRANT SELECT ON public.sandbox_broker_jobs TO sandbox_broker_provisioner_owner;
GRANT UPDATE (job_id) ON public.sandbox_broker_jobs
    TO sandbox_broker_provisioner_owner;
GRANT SELECT, UPDATE ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_provisioner_owner;
GRANT SELECT, INSERT ON public.sandbox_broker_resources
    TO sandbox_broker_provisioner_owner;
GRANT UPDATE (resource_key) ON public.sandbox_broker_resources
    TO sandbox_broker_provisioner_owner;

-- Claim one due intent. The caller supplies only a hash; the raw one-time
-- token is generated and retained by the trusted Provisioner process.
CREATE OR REPLACE FUNCTION public.sandbox_broker_claim_provisioning_intent(
    p_provisioner_id TEXT,
    p_lease_token_hash TEXT,
    p_lease_seconds INTEGER DEFAULT 60
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $claim_provisioning$
DECLARE
    selected_intent TEXT;
    exhausted_job RECORD;
    claimed JSONB;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_provisioner_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_lease_seconds IS NULL OR p_lease_seconds NOT BETWEEN 10 AND 300 THEN
        RAISE EXCEPTION 'provisioner claim arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    -- Quarantine exhausted attempts using the same job-first lock order
    -- as every other Provisioner operation to avoid lock-order deadlocks.
    FOR exhausted_job IN
        SELECT j.job_id
        FROM public.sandbox_broker_jobs AS j
        JOIN public.sandbox_broker_provisioning_intents AS i
          ON i.job_id = j.job_id
        WHERE i.lifecycle_state IN ('INTENT_RECORDED', 'CREATE_REQUESTED')
          AND i.attempt_count >= i.attempt_limit
          AND i.manual_review_required = FALSE
          AND (i.lease_expires_at IS NULL
               OR i.lease_expires_at <= clock_timestamp())
        ORDER BY j.job_id ASC
        FOR UPDATE OF j SKIP LOCKED
    LOOP
        UPDATE public.sandbox_broker_provisioning_intents AS i
        SET manual_review_required = TRUE,
            lease_owner = NULL,
            lease_token_hash = NULL,
            lease_expires_at = NULL,
            lease_deadline_at = NULL,
            last_error_code = COALESCE(i.last_error_code, 'ATTEMPTS_EXHAUSTED'),
            revision = i.revision + 1,
            updated_at = clock_timestamp()
        WHERE i.job_id = exhausted_job.job_id
          AND i.attempt_count >= i.attempt_limit
          AND i.manual_review_required = FALSE
          AND (i.lease_expires_at IS NULL
               OR i.lease_expires_at <= clock_timestamp());
    END LOOP;

    SELECT i.intent_key
      INTO selected_intent
    FROM public.sandbox_broker_provisioning_intents AS i
    JOIN public.sandbox_broker_jobs AS j ON j.job_id = i.job_id
    WHERE j.state = 'STARTING'
      AND i.lifecycle_state IN ('INTENT_RECORDED', 'CREATE_REQUESTED')
      AND i.next_attempt_at <= clock_timestamp()
      AND i.manual_review_required = FALSE
      AND i.attempt_count < i.attempt_limit
      AND (i.lease_expires_at IS NULL OR i.lease_expires_at <= clock_timestamp())
    ORDER BY i.next_attempt_at ASC, i.created_at ASC, i.intent_key ASC
    LIMIT 1
    FOR UPDATE OF j SKIP LOCKED;

    IF NOT FOUND THEN
        RETURN NULL;
    END IF;

    -- Keep lock order consistent with mark/register: broker job first,
    -- provisioning intent second. The job lock excludes a competing claim.
    PERFORM 1
    FROM public.sandbox_broker_provisioning_intents AS i
    WHERE i.intent_key = selected_intent
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN NULL;
    END IF;

    UPDATE public.sandbox_broker_provisioning_intents AS i
    SET attempt_count = i.attempt_count + 1,
        lease_owner = p_provisioner_id,
        lease_token_hash = p_lease_token_hash,
        lease_expires_at = clock_timestamp() + make_interval(secs => p_lease_seconds),
        lease_deadline_at = clock_timestamp() + INTERVAL '10 minutes',
        last_attempt_at = clock_timestamp(),
        revision = i.revision + 1,
        updated_at = clock_timestamp()
    WHERE i.intent_key = selected_intent
    RETURNING jsonb_build_object(
        'intent_key', i.intent_key,
        'job_id', i.job_id,
        'tenant_id', i.tenant_id,
        'request_fingerprint', i.request_fingerprint,
        'provider', i.provider,
        'account_scope', i.account_scope,
        'idempotency_key', i.idempotency_key,
        'resource_profile_version', i.resource_profile_version,
        'policy_version', i.policy_version,
        'lifecycle_state', i.lifecycle_state,
        'revision', i.revision,
        'attempt_count', i.attempt_count,
        'lease_expires_at', i.lease_expires_at,
        'lease_deadline_at', i.lease_deadline_at
    ) INTO claimed;

    RETURN claimed;
END;
$claim_provisioning$;

-- Heartbeats extend only a live lease and never beyond its fixed deadline.
-- They do not change revision, so the claim's fencing revision remains stable.
CREATE OR REPLACE FUNCTION public.sandbox_broker_heartbeat_provisioning(
    p_job_id TEXT,
    p_provisioner_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_revision BIGINT,
    p_lease_seconds INTEGER DEFAULT 60
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $heartbeat_provisioning$
DECLARE
    job_state TEXT;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_provisioner_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 1
       OR p_lease_seconds IS NULL OR p_lease_seconds NOT BETWEEN 10 AND 300 THEN
        RAISE EXCEPTION 'provisioner heartbeat arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT j.state INTO job_state
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RETURN FALSE;
    END IF;

    UPDATE public.sandbox_broker_provisioning_intents AS i
    SET lease_expires_at = GREATEST(
            i.lease_expires_at,
            LEAST(
                clock_timestamp() + make_interval(secs => p_lease_seconds),
                i.lease_deadline_at
            )
        ),
        updated_at = clock_timestamp()
    FROM public.sandbox_broker_jobs AS j
    WHERE i.job_id = p_job_id
      AND j.job_id = i.job_id
      AND j.state = 'STARTING'
      AND i.lease_owner = p_provisioner_id
      AND i.lease_token_hash = p_lease_token_hash
      AND i.revision = p_expected_revision
      AND i.lease_expires_at > clock_timestamp()
      AND i.lease_deadline_at > clock_timestamp();

    RETURN FOUND;
END;
$heartbeat_provisioning$;

-- Replace the unfenced transition with a lease-token/revision-fenced version.
CREATE OR REPLACE FUNCTION public.sandbox_broker_mark_create_requested(
    p_job_id TEXT,
    p_intent_key TEXT,
    p_provisioner_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_revision BIGINT
)
RETURNS BIGINT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $mark_create_requested_fenced$
DECLARE
    next_revision BIGINT;
    job_state TEXT;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}    SET lifecycle_state = 'CREATE_REQUESTED',
        revision = i.revision + 1,
        updated_at = clock_timestamp()
    FROM public.sandbox_broker_jobs AS j
    WHERE i.job_id = p_job_id
      AND j.job_id = i.job_id
      AND j.state = 'STARTING'
      AND i.intent_key = p_intent_key
      AND i.lifecycle_state = 'INTENT_RECORDED'
      AND i.revision = p_expected_revision
      AND i.lease_owner = p_provisioner_id
      AND i.lease_token_hash = p_lease_token_hash
      AND i.lease_expires_at > clock_timestamp()
      AND i.lease_deadline_at > clock_timestamp()
    RETURNING i.revision INTO next_revision;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioner lease, intent state, or revision is stale'
            USING ERRCODE = '22023';
    END IF;

    RETURN next_revision;
END;
$mark_create_requested_fenced$;

-- Resource registration is also fenced. A stale process cannot register a
-- provider response after its lease expires or a newer attempt takes over.
CREATE OR REPLACE FUNCTION public.sandbox_broker_register_resource(
    p_resource_key TEXT,
    p_job_id TEXT,
    p_provider TEXT,
    p_account_scope TEXT,
    p_resource_id TEXT,
    p_idempotency_key TEXT,
    p_provisioner_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_revision BIGINT
)
RETURNS TEXT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $register_resource_fenced$
DECLARE
    intent_row public.sandbox_broker_provisioning_intents%ROWTYPE;
    existing public.sandbox_broker_resources%ROWTYPE;
    job_state TEXT;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_provisioner_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 1 THEN
        RAISE EXCEPTION 'resource registration lease arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT j.state INTO job_state
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
    FOR UPDATE;

    IF job_state IS DISTINCT FROM 'STARTING' THEN
        RAISE EXCEPTION 'resource registration requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    SELECT * INTO intent_row
    FROM public.sandbox_broker_provisioning_intents AS i
    WHERE i.job_id = p_job_id
      AND i.lease_owner = p_provisioner_id
      AND i.lease_token_hash = p_lease_token_hash
      AND i.revision = p_expected_revision
      AND i.lease_expires_at > clock_timestamp()
      AND i.lease_deadline_at > clock_timestamp()
    FOR UPDATE;

    IF NOT FOUND
       OR intent_row.lifecycle_state <> 'CREATE_REQUESTED'
       OR intent_row.provider IS DISTINCT FROM p_provider
       OR intent_row.account_scope IS DISTINCT FROM p_account_scope
       OR intent_row.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'matching live provisioner lease and create intent required'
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

    IF NOT FOUND
       OR existing.resource_key IS DISTINCT FROM p_resource_key
       OR existing.provider IS DISTINCT FROM p_provider
       OR existing.account_scope IS DISTINCT FROM p_account_scope
       OR existing.resource_id IS DISTINCT FROM p_resource_id
       OR existing.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'resource identity conflicts with the leased intent'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_provisioning_intents
    SET lifecycle_state = 'RESOURCE_IDENTIFIED',
        revision = revision + 1,
        lease_owner = NULL,
        lease_token_hash = NULL,
        lease_expires_at = NULL,
        lease_deadline_at = NULL,
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND intent_key = intent_row.intent_key
      AND lifecycle_state = 'CREATE_REQUESTED'
      AND revision = p_expected_revision
      AND lease_owner = p_provisioner_id
      AND lease_token_hash = p_lease_token_hash
      AND lease_expires_at > clock_timestamp()
      AND lease_deadline_at > clock_timestamp();

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioner lease expired during resource registration'
            USING ERRCODE = '22023';
    END IF;

    RETURN existing.resource_key;
END;
$register_resource_fenced$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_provisioner_owner;
ALTER FUNCTION public.sandbox_broker_claim_provisioning_intent(TEXT, TEXT, INTEGER)
    OWNER TO sandbox_broker_provisioner_owner;
ALTER FUNCTION public.sandbox_broker_heartbeat_provisioning(TEXT, TEXT, TEXT, BIGINT, INTEGER)
    OWNER TO sandbox_broker_provisioner_owner;
ALTER FUNCTION public.sandbox_broker_mark_create_requested(TEXT, TEXT, TEXT, TEXT, BIGINT)
    OWNER TO sandbox_broker_provisioner_owner;
ALTER FUNCTION public.sandbox_broker_register_resource(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT)
    OWNER TO sandbox_broker_provisioner_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_provisioner_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_claim_provisioning_intent(TEXT, TEXT, INTEGER)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_heartbeat_provisioning(TEXT, TEXT, TEXT, BIGINT, INTEGER)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(TEXT, TEXT, BIGINT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor, sandbox_broker_provisioner;
REVOKE ALL ON FUNCTION public.sandbox_broker_register_resource(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor, sandbox_broker_provisioner;

REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(TEXT, TEXT, TEXT, TEXT, BIGINT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_register_resource(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor;

GRANT EXECUTE ON FUNCTION public.sandbox_broker_claim_provisioning_intent(TEXT, TEXT, INTEGER)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_heartbeat_provisioning(TEXT, TEXT, TEXT, BIGINT, INTEGER)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_mark_create_requested(TEXT, TEXT, TEXT, TEXT, BIGINT)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_register_resource(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT)
    TO sandbox_broker_provisioner;

       OR COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}    SET lifecycle_state = 'CREATE_REQUESTED',
        revision = i.revision + 1,
        updated_at = clock_timestamp()
    FROM public.sandbox_broker_jobs AS j
    WHERE i.job_id = p_job_id
      AND j.job_id = i.job_id
      AND j.state = 'STARTING'
      AND i.intent_key = p_intent_key
      AND i.lifecycle_state = 'INTENT_RECORDED'
      AND i.revision = p_expected_revision
      AND i.lease_owner = p_provisioner_id
      AND i.lease_token_hash = p_lease_token_hash
      AND i.lease_expires_at > clock_timestamp()
      AND i.lease_deadline_at > clock_timestamp()
    RETURNING i.revision INTO next_revision;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioner lease, intent state, or revision is stale'
            USING ERRCODE = '22023';
    END IF;

    RETURN next_revision;
END;
$mark_create_requested_fenced$;

-- Resource registration is also fenced. A stale process cannot register a
-- provider response after its lease expires or a newer attempt takes over.
CREATE OR REPLACE FUNCTION public.sandbox_broker_register_resource(
    p_resource_key TEXT,
    p_job_id TEXT,
    p_provider TEXT,
    p_account_scope TEXT,
    p_resource_id TEXT,
    p_idempotency_key TEXT,
    p_provisioner_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_revision BIGINT
)
RETURNS TEXT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $register_resource_fenced$
DECLARE
    intent_row public.sandbox_broker_provisioning_intents%ROWTYPE;
    existing public.sandbox_broker_resources%ROWTYPE;
    job_state TEXT;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_provisioner_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 1 THEN
        RAISE EXCEPTION 'resource registration lease arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT j.state INTO job_state
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
    FOR UPDATE;

    IF job_state IS DISTINCT FROM 'STARTING' THEN
        RAISE EXCEPTION 'resource registration requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    SELECT * INTO intent_row
    FROM public.sandbox_broker_provisioning_intents AS i
    WHERE i.job_id = p_job_id
      AND i.lease_owner = p_provisioner_id
      AND i.lease_token_hash = p_lease_token_hash
      AND i.revision = p_expected_revision
      AND i.lease_expires_at > clock_timestamp()
      AND i.lease_deadline_at > clock_timestamp()
    FOR UPDATE;

    IF NOT FOUND
       OR intent_row.lifecycle_state <> 'CREATE_REQUESTED'
       OR intent_row.provider IS DISTINCT FROM p_provider
       OR intent_row.account_scope IS DISTINCT FROM p_account_scope
       OR intent_row.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'matching live provisioner lease and create intent required'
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

    IF NOT FOUND
       OR existing.resource_key IS DISTINCT FROM p_resource_key
       OR existing.provider IS DISTINCT FROM p_provider
       OR existing.account_scope IS DISTINCT FROM p_account_scope
       OR existing.resource_id IS DISTINCT FROM p_resource_id
       OR existing.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'resource identity conflicts with the leased intent'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_provisioning_intents
    SET lifecycle_state = 'RESOURCE_IDENTIFIED',
        revision = revision + 1,
        lease_owner = NULL,
        lease_token_hash = NULL,
        lease_expires_at = NULL,
        lease_deadline_at = NULL,
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND intent_key = intent_row.intent_key
      AND lifecycle_state = 'CREATE_REQUESTED'
      AND revision = p_expected_revision
      AND lease_owner = p_provisioner_id
      AND lease_token_hash = p_lease_token_hash
      AND lease_expires_at > clock_timestamp()
      AND lease_deadline_at > clock_timestamp();

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioner lease expired during resource registration'
            USING ERRCODE = '22023';
    END IF;

    RETURN existing.resource_key;
END;
$register_resource_fenced$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_provisioner_owner;
ALTER FUNCTION public.sandbox_broker_claim_provisioning_intent(TEXT, TEXT, INTEGER)
    OWNER TO sandbox_broker_provisioner_owner;
ALTER FUNCTION public.sandbox_broker_heartbeat_provisioning(TEXT, TEXT, TEXT, BIGINT, INTEGER)
    OWNER TO sandbox_broker_provisioner_owner;
ALTER FUNCTION public.sandbox_broker_mark_create_requested(TEXT, TEXT, TEXT, TEXT, BIGINT)
    OWNER TO sandbox_broker_provisioner_owner;
ALTER FUNCTION public.sandbox_broker_register_resource(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT)
    OWNER TO sandbox_broker_provisioner_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_provisioner_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_claim_provisioning_intent(TEXT, TEXT, INTEGER)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_heartbeat_provisioning(TEXT, TEXT, TEXT, BIGINT, INTEGER)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(TEXT, TEXT, BIGINT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor, sandbox_broker_provisioner;
REVOKE ALL ON FUNCTION public.sandbox_broker_register_resource(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor, sandbox_broker_provisioner;

REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(TEXT, TEXT, TEXT, TEXT, BIGINT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_register_resource(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor;

GRANT EXECUTE ON FUNCTION public.sandbox_broker_claim_provisioning_intent(TEXT, TEXT, INTEGER)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_heartbeat_provisioning(TEXT, TEXT, TEXT, BIGINT, INTEGER)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_mark_create_requested(TEXT, TEXT, TEXT, TEXT, BIGINT)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_register_resource(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT)
    TO sandbox_broker_provisioner;

       OR COALESCE(p_provisioner_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}    SET lifecycle_state = 'CREATE_REQUESTED',
        revision = i.revision + 1,
        updated_at = clock_timestamp()
    FROM public.sandbox_broker_jobs AS j
    WHERE i.job_id = p_job_id
      AND j.job_id = i.job_id
      AND j.state = 'STARTING'
      AND i.intent_key = p_intent_key
      AND i.lifecycle_state = 'INTENT_RECORDED'
      AND i.revision = p_expected_revision
      AND i.lease_owner = p_provisioner_id
      AND i.lease_token_hash = p_lease_token_hash
      AND i.lease_expires_at > clock_timestamp()
      AND i.lease_deadline_at > clock_timestamp()
    RETURNING i.revision INTO next_revision;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioner lease, intent state, or revision is stale'
            USING ERRCODE = '22023';
    END IF;

    RETURN next_revision;
END;
$mark_create_requested_fenced$;

-- Resource registration is also fenced. A stale process cannot register a
-- provider response after its lease expires or a newer attempt takes over.
CREATE OR REPLACE FUNCTION public.sandbox_broker_register_resource(
    p_resource_key TEXT,
    p_job_id TEXT,
    p_provider TEXT,
    p_account_scope TEXT,
    p_resource_id TEXT,
    p_idempotency_key TEXT,
    p_provisioner_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_revision BIGINT
)
RETURNS TEXT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $register_resource_fenced$
DECLARE
    intent_row public.sandbox_broker_provisioning_intents%ROWTYPE;
    existing public.sandbox_broker_resources%ROWTYPE;
    job_state TEXT;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_provisioner_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 1 THEN
        RAISE EXCEPTION 'resource registration lease arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT j.state INTO job_state
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
    FOR UPDATE;

    IF job_state IS DISTINCT FROM 'STARTING' THEN
        RAISE EXCEPTION 'resource registration requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    SELECT * INTO intent_row
    FROM public.sandbox_broker_provisioning_intents AS i
    WHERE i.job_id = p_job_id
      AND i.lease_owner = p_provisioner_id
      AND i.lease_token_hash = p_lease_token_hash
      AND i.revision = p_expected_revision
      AND i.lease_expires_at > clock_timestamp()
      AND i.lease_deadline_at > clock_timestamp()
    FOR UPDATE;

    IF NOT FOUND
       OR intent_row.lifecycle_state <> 'CREATE_REQUESTED'
       OR intent_row.provider IS DISTINCT FROM p_provider
       OR intent_row.account_scope IS DISTINCT FROM p_account_scope
       OR intent_row.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'matching live provisioner lease and create intent required'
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

    IF NOT FOUND
       OR existing.resource_key IS DISTINCT FROM p_resource_key
       OR existing.provider IS DISTINCT FROM p_provider
       OR existing.account_scope IS DISTINCT FROM p_account_scope
       OR existing.resource_id IS DISTINCT FROM p_resource_id
       OR existing.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'resource identity conflicts with the leased intent'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_provisioning_intents
    SET lifecycle_state = 'RESOURCE_IDENTIFIED',
        revision = revision + 1,
        lease_owner = NULL,
        lease_token_hash = NULL,
        lease_expires_at = NULL,
        lease_deadline_at = NULL,
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND intent_key = intent_row.intent_key
      AND lifecycle_state = 'CREATE_REQUESTED'
      AND revision = p_expected_revision
      AND lease_owner = p_provisioner_id
      AND lease_token_hash = p_lease_token_hash
      AND lease_expires_at > clock_timestamp()
      AND lease_deadline_at > clock_timestamp();

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioner lease expired during resource registration'
            USING ERRCODE = '22023';
    END IF;

    RETURN existing.resource_key;
END;
$register_resource_fenced$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_provisioner_owner;
ALTER FUNCTION public.sandbox_broker_claim_provisioning_intent(TEXT, TEXT, INTEGER)
    OWNER TO sandbox_broker_provisioner_owner;
ALTER FUNCTION public.sandbox_broker_heartbeat_provisioning(TEXT, TEXT, TEXT, BIGINT, INTEGER)
    OWNER TO sandbox_broker_provisioner_owner;
ALTER FUNCTION public.sandbox_broker_mark_create_requested(TEXT, TEXT, TEXT, TEXT, BIGINT)
    OWNER TO sandbox_broker_provisioner_owner;
ALTER FUNCTION public.sandbox_broker_register_resource(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT)
    OWNER TO sandbox_broker_provisioner_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_provisioner_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_claim_provisioning_intent(TEXT, TEXT, INTEGER)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_heartbeat_provisioning(TEXT, TEXT, TEXT, BIGINT, INTEGER)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(TEXT, TEXT, BIGINT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor, sandbox_broker_provisioner;
REVOKE ALL ON FUNCTION public.sandbox_broker_register_resource(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor, sandbox_broker_provisioner;

REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(TEXT, TEXT, TEXT, TEXT, BIGINT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_register_resource(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor;

GRANT EXECUTE ON FUNCTION public.sandbox_broker_claim_provisioning_intent(TEXT, TEXT, INTEGER)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_heartbeat_provisioning(TEXT, TEXT, TEXT, BIGINT, INTEGER)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_mark_create_requested(TEXT, TEXT, TEXT, TEXT, BIGINT)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_register_resource(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT)
    TO sandbox_broker_provisioner;

       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}    SET lifecycle_state = 'CREATE_REQUESTED',
        revision = i.revision + 1,
        updated_at = clock_timestamp()
    FROM public.sandbox_broker_jobs AS j
    WHERE i.job_id = p_job_id
      AND j.job_id = i.job_id
      AND j.state = 'STARTING'
      AND i.intent_key = p_intent_key
      AND i.lifecycle_state = 'INTENT_RECORDED'
      AND i.revision = p_expected_revision
      AND i.lease_owner = p_provisioner_id
      AND i.lease_token_hash = p_lease_token_hash
      AND i.lease_expires_at > clock_timestamp()
      AND i.lease_deadline_at > clock_timestamp()
    RETURNING i.revision INTO next_revision;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioner lease, intent state, or revision is stale'
            USING ERRCODE = '22023';
    END IF;

    RETURN next_revision;
END;
$mark_create_requested_fenced$;

-- Resource registration is also fenced. A stale process cannot register a
-- provider response after its lease expires or a newer attempt takes over.
CREATE OR REPLACE FUNCTION public.sandbox_broker_register_resource(
    p_resource_key TEXT,
    p_job_id TEXT,
    p_provider TEXT,
    p_account_scope TEXT,
    p_resource_id TEXT,
    p_idempotency_key TEXT,
    p_provisioner_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_revision BIGINT
)
RETURNS TEXT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $register_resource_fenced$
DECLARE
    intent_row public.sandbox_broker_provisioning_intents%ROWTYPE;
    existing public.sandbox_broker_resources%ROWTYPE;
    job_state TEXT;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_provisioner_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 1 THEN
        RAISE EXCEPTION 'resource registration lease arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT j.state INTO job_state
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
    FOR UPDATE;

    IF job_state IS DISTINCT FROM 'STARTING' THEN
        RAISE EXCEPTION 'resource registration requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    SELECT * INTO intent_row
    FROM public.sandbox_broker_provisioning_intents AS i
    WHERE i.job_id = p_job_id
      AND i.lease_owner = p_provisioner_id
      AND i.lease_token_hash = p_lease_token_hash
      AND i.revision = p_expected_revision
      AND i.lease_expires_at > clock_timestamp()
      AND i.lease_deadline_at > clock_timestamp()
    FOR UPDATE;

    IF NOT FOUND
       OR intent_row.lifecycle_state <> 'CREATE_REQUESTED'
       OR intent_row.provider IS DISTINCT FROM p_provider
       OR intent_row.account_scope IS DISTINCT FROM p_account_scope
       OR intent_row.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'matching live provisioner lease and create intent required'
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

    IF NOT FOUND
       OR existing.resource_key IS DISTINCT FROM p_resource_key
       OR existing.provider IS DISTINCT FROM p_provider
       OR existing.account_scope IS DISTINCT FROM p_account_scope
       OR existing.resource_id IS DISTINCT FROM p_resource_id
       OR existing.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'resource identity conflicts with the leased intent'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_provisioning_intents
    SET lifecycle_state = 'RESOURCE_IDENTIFIED',
        revision = revision + 1,
        lease_owner = NULL,
        lease_token_hash = NULL,
        lease_expires_at = NULL,
        lease_deadline_at = NULL,
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND intent_key = intent_row.intent_key
      AND lifecycle_state = 'CREATE_REQUESTED'
      AND revision = p_expected_revision
      AND lease_owner = p_provisioner_id
      AND lease_token_hash = p_lease_token_hash
      AND lease_expires_at > clock_timestamp()
      AND lease_deadline_at > clock_timestamp();

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioner lease expired during resource registration'
            USING ERRCODE = '22023';
    END IF;

    RETURN existing.resource_key;
END;
$register_resource_fenced$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_provisioner_owner;
ALTER FUNCTION public.sandbox_broker_claim_provisioning_intent(TEXT, TEXT, INTEGER)
    OWNER TO sandbox_broker_provisioner_owner;
ALTER FUNCTION public.sandbox_broker_heartbeat_provisioning(TEXT, TEXT, TEXT, BIGINT, INTEGER)
    OWNER TO sandbox_broker_provisioner_owner;
ALTER FUNCTION public.sandbox_broker_mark_create_requested(TEXT, TEXT, TEXT, TEXT, BIGINT)
    OWNER TO sandbox_broker_provisioner_owner;
ALTER FUNCTION public.sandbox_broker_register_resource(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT)
    OWNER TO sandbox_broker_provisioner_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_provisioner_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_claim_provisioning_intent(TEXT, TEXT, INTEGER)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_heartbeat_provisioning(TEXT, TEXT, TEXT, BIGINT, INTEGER)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(TEXT, TEXT, BIGINT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor, sandbox_broker_provisioner;
REVOKE ALL ON FUNCTION public.sandbox_broker_register_resource(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor, sandbox_broker_provisioner;

REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(TEXT, TEXT, TEXT, TEXT, BIGINT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_register_resource(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor;

GRANT EXECUTE ON FUNCTION public.sandbox_broker_claim_provisioning_intent(TEXT, TEXT, INTEGER)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_heartbeat_provisioning(TEXT, TEXT, TEXT, BIGINT, INTEGER)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_mark_create_requested(TEXT, TEXT, TEXT, TEXT, BIGINT)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_register_resource(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT)
    TO sandbox_broker_provisioner;

       OR p_expected_revision IS NULL OR p_expected_revision < 1 THEN
        RAISE EXCEPTION 'create-request transition arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT j.state INTO job_state
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'create request requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_provisioning_intents AS i
    SET lifecycle_state = 'CREATE_REQUESTED',
        revision = i.revision + 1,
        updated_at = clock_timestamp()
    FROM public.sandbox_broker_jobs AS j
    WHERE i.job_id = p_job_id
      AND j.job_id = i.job_id
      AND j.state = 'STARTING'
      AND i.intent_key = p_intent_key
      AND i.lifecycle_state = 'INTENT_RECORDED'
      AND i.revision = p_expected_revision
      AND i.lease_owner = p_provisioner_id
      AND i.lease_token_hash = p_lease_token_hash
      AND i.lease_expires_at > clock_timestamp()
      AND i.lease_deadline_at > clock_timestamp()
    RETURNING i.revision INTO next_revision;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioner lease, intent state, or revision is stale'
            USING ERRCODE = '22023';
    END IF;

    RETURN next_revision;
END;
$mark_create_requested_fenced$;

-- Resource registration is also fenced. A stale process cannot register a
-- provider response after its lease expires or a newer attempt takes over.
CREATE OR REPLACE FUNCTION public.sandbox_broker_register_resource(
    p_resource_key TEXT,
    p_job_id TEXT,
    p_provider TEXT,
    p_account_scope TEXT,
    p_resource_id TEXT,
    p_idempotency_key TEXT,
    p_provisioner_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_revision BIGINT
)
RETURNS TEXT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $register_resource_fenced$
DECLARE
    intent_row public.sandbox_broker_provisioning_intents%ROWTYPE;
    existing public.sandbox_broker_resources%ROWTYPE;
    job_state TEXT;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_provisioner_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 1 THEN
        RAISE EXCEPTION 'resource registration lease arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT j.state INTO job_state
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
    FOR UPDATE;

    IF job_state IS DISTINCT FROM 'STARTING' THEN
        RAISE EXCEPTION 'resource registration requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    SELECT * INTO intent_row
    FROM public.sandbox_broker_provisioning_intents AS i
    WHERE i.job_id = p_job_id
      AND i.lease_owner = p_provisioner_id
      AND i.lease_token_hash = p_lease_token_hash
      AND i.revision = p_expected_revision
      AND i.lease_expires_at > clock_timestamp()
      AND i.lease_deadline_at > clock_timestamp()
    FOR UPDATE;

    IF NOT FOUND
       OR intent_row.lifecycle_state <> 'CREATE_REQUESTED'
       OR intent_row.provider IS DISTINCT FROM p_provider
       OR intent_row.account_scope IS DISTINCT FROM p_account_scope
       OR intent_row.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'matching live provisioner lease and create intent required'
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

    IF NOT FOUND
       OR existing.resource_key IS DISTINCT FROM p_resource_key
       OR existing.provider IS DISTINCT FROM p_provider
       OR existing.account_scope IS DISTINCT FROM p_account_scope
       OR existing.resource_id IS DISTINCT FROM p_resource_id
       OR existing.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'resource identity conflicts with the leased intent'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_provisioning_intents
    SET lifecycle_state = 'RESOURCE_IDENTIFIED',
        revision = revision + 1,
        lease_owner = NULL,
        lease_token_hash = NULL,
        lease_expires_at = NULL,
        lease_deadline_at = NULL,
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND intent_key = intent_row.intent_key
      AND lifecycle_state = 'CREATE_REQUESTED'
      AND revision = p_expected_revision
      AND lease_owner = p_provisioner_id
      AND lease_token_hash = p_lease_token_hash
      AND lease_expires_at > clock_timestamp()
      AND lease_deadline_at > clock_timestamp();

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioner lease expired during resource registration'
            USING ERRCODE = '22023';
    END IF;

    RETURN existing.resource_key;
END;
$register_resource_fenced$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_provisioner_owner;
ALTER FUNCTION public.sandbox_broker_claim_provisioning_intent(TEXT, TEXT, INTEGER)
    OWNER TO sandbox_broker_provisioner_owner;
ALTER FUNCTION public.sandbox_broker_heartbeat_provisioning(TEXT, TEXT, TEXT, BIGINT, INTEGER)
    OWNER TO sandbox_broker_provisioner_owner;
ALTER FUNCTION public.sandbox_broker_mark_create_requested(TEXT, TEXT, TEXT, TEXT, BIGINT)
    OWNER TO sandbox_broker_provisioner_owner;
ALTER FUNCTION public.sandbox_broker_register_resource(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT)
    OWNER TO sandbox_broker_provisioner_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_provisioner_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_claim_provisioning_intent(TEXT, TEXT, INTEGER)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_heartbeat_provisioning(TEXT, TEXT, TEXT, BIGINT, INTEGER)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(TEXT, TEXT, BIGINT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor, sandbox_broker_provisioner;
REVOKE ALL ON FUNCTION public.sandbox_broker_register_resource(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor, sandbox_broker_provisioner;

REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(TEXT, TEXT, TEXT, TEXT, BIGINT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_register_resource(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor;

GRANT EXECUTE ON FUNCTION public.sandbox_broker_claim_provisioning_intent(TEXT, TEXT, INTEGER)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_heartbeat_provisioning(TEXT, TEXT, TEXT, BIGINT, INTEGER)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_mark_create_requested(TEXT, TEXT, TEXT, TEXT, BIGINT)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_register_resource(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, BIGINT)
    TO sandbox_broker_provisioner;
