-- Durable, provider-neutral intent recorded before any external create call.
-- Apply after 20261220g_sandbox_broker_resource_evidence.sql.
-- This migration does not call a provider or start an isolated runtime.

CREATE TABLE IF NOT EXISTS public.sandbox_broker_provisioning_intents (
    intent_key TEXT PRIMARY KEY
        CHECK (intent_key ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'),
    job_id TEXT NOT NULL UNIQUE
        REFERENCES public.sandbox_broker_jobs(job_id) ON DELETE RESTRICT,
    tenant_id TEXT NOT NULL
        CHECK (tenant_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'),
    request_fingerprint CHAR(64) NOT NULL
        CHECK (request_fingerprint ~ '^[0-9a-f]{64}$'),
    provider TEXT NOT NULL
        CHECK (provider ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'),
    account_scope TEXT NOT NULL
        CHECK (account_scope ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'),
        CHECK (idempotency_key ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'),
    resource_profile_version TEXT NOT NULL
        CHECK (resource_profile_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    policy_version TEXT NOT NULL
        CHECK (policy_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    lifecycle_state TEXT NOT NULL DEFAULT 'INTENT_RECORDED'
        CHECK (lifecycle_state IN (
            'INTENT_RECORDED', 'CREATE_REQUESTED', 'RESOURCE_IDENTIFIED',
            'ACTIVE', 'UNKNOWN'
        )),
    revision BIGINT NOT NULL DEFAULT 0 CHECK (revision >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT sandbox_broker_provisioning_provider_idempotency
        UNIQUE (provider, account_scope, idempotency_key)
);

CREATE INDEX IF NOT EXISTS sandbox_broker_provisioning_intents_state_idx
    ON public.sandbox_broker_provisioning_intents
        (lifecycle_state, updated_at, job_id);

REVOKE ALL PRIVILEGES ON public.sandbox_broker_provisioning_intents
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor, sandbox_broker_provisioner;

GRANT SELECT ON public.sandbox_broker_jobs TO sandbox_broker_resource_owner;
GRANT UPDATE (job_id) ON public.sandbox_broker_jobs
    TO sandbox_broker_resource_owner;
GRANT SELECT, INSERT ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT UPDATE (intent_key)
    ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT UPDATE (lifecycle_state, revision, updated_at)
    ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT USAGE ON SCHEMA public TO sandbox_broker_provisioner;

-- This function durably records the exact provider/account/idempotency tuple
-- before a provider API is called. It is intentionally not a create operation.
CREATE OR REPLACE FUNCTION public.sandbox_broker_record_provisioning_intent(
    p_intent_key TEXT,
    p_job_id TEXT,
    p_provider TEXT,
    p_account_scope TEXT,
    p_idempotency_key TEXT,
    p_resource_profile_version TEXT,
    p_policy_version TEXT
)
RETURNS TEXT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $record_intent$
DECLARE
    job_state TEXT;
    job_tenant TEXT;
    job_fingerprint TEXT;
    job_profile TEXT;
    existing public.sandbox_broker_provisioning_intents%ROWTYPE;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_provider, '') !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
       OR COALESCE(p_account_scope, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}
       OR COALESCE(p_idempotency_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_resource_profile_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'
       OR COALESCE(p_policy_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$' THEN
        RAISE EXCEPTION 'provisioning intent arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT j.state, j.tenant_id, j.request_fingerprint,
           j.record ->> 'resource_profile_version'
      INTO job_state, job_tenant, job_fingerprint, job_profile
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'provisioning intent requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    IF job_profile IS DISTINCT FROM p_resource_profile_version THEN
        RAISE EXCEPTION 'resource profile does not match the admitted job'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO public.sandbox_broker_provisioning_intents (
        intent_key, job_id, tenant_id, request_fingerprint, provider,
        account_scope, idempotency_key, resource_profile_version, policy_version
    )
    VALUES (
        p_intent_key, p_job_id, job_tenant, job_fingerprint, p_provider,
        p_account_scope, p_idempotency_key, p_resource_profile_version, p_policy_version
    )
    ON CONFLICT (job_id) DO NOTHING;

    SELECT * INTO existing
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent identity conflicts with another job or key'
            USING ERRCODE = '23505';
    END IF;

    IF existing.intent_key IS DISTINCT FROM p_intent_key
       OR existing.tenant_id IS DISTINCT FROM job_tenant
       OR existing.request_fingerprint IS DISTINCT FROM job_fingerprint
       OR existing.provider IS DISTINCT FROM p_provider
       OR existing.account_scope IS DISTINCT FROM p_account_scope
       OR existing.idempotency_key IS DISTINCT FROM p_idempotency_key
       OR existing.resource_profile_version IS DISTINCT FROM p_resource_profile_version
       OR existing.policy_version IS DISTINCT FROM p_policy_version THEN
        RAISE EXCEPTION 'provisioning intent replay changed immutable identity'
            USING ERRCODE = '22023';
    END IF;

    RETURN existing.intent_key;
END;
$record_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_get_provisioning_intent(
    p_job_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $get_intent$
DECLARE
    intent_record JSONB;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$' THEN
        RAISE EXCEPTION 'job ID is invalid' USING ERRCODE = '22023';
    END IF;

    SELECT pg_catalog.to_jsonb(i) INTO intent_record
    FROM public.sandbox_broker_provisioning_intents AS i
    WHERE i.job_id = p_job_id;

    RETURN intent_record;
END;
$get_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_mark_create_requested(
    p_job_id TEXT,
    p_intent_key TEXT,
    p_expected_revision BIGINT
)
RETURNS BIGINT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $mark_create_requested$
DECLARE
    job_state TEXT;
    next_revision BIGINT;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 0 THEN
        RAISE EXCEPTION 'create-request transition arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    -- Keep the lock order consistent with intent recording and resource
    -- registration: broker job first, then its provisioning intent.
    SELECT state INTO job_state
    FROM public.sandbox_broker_jobs
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'create request requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_provisioning_intents
    SET lifecycle_state = 'CREATE_REQUESTED',
        revision = revision + 1,
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND intent_key = p_intent_key
      AND lifecycle_state = 'INTENT_RECORDED'
      AND revision = p_expected_revision
    RETURNING revision INTO next_revision;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent state or revision is stale'
            USING ERRCODE = '22023';
    END IF;

    RETURN next_revision;
END;
$mark_create_requested$;

-- Resource registration must consume the durable intent. This replaces the
-- earlier six-argument registration body so no provisioner can bypass the
-- pre-create intent by writing a resource identity directly.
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
AS $register_resource_with_intent$
DECLARE
    job_state TEXT;
    intent_row public.sandbox_broker_provisioning_intents%ROWTYPE;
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

    SELECT * INTO intent_row
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND
       OR intent_row.lifecycle_state NOT IN ('CREATE_REQUESTED', 'RESOURCE_IDENTIFIED')
       OR intent_row.provider IS DISTINCT FROM p_provider
       OR intent_row.account_scope IS DISTINCT FROM p_account_scope
       OR intent_row.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'matching create-requested provisioning intent is required'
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

    IF intent_row.lifecycle_state = 'CREATE_REQUESTED' THEN
        UPDATE public.sandbox_broker_provisioning_intents
        SET lifecycle_state = 'RESOURCE_IDENTIFIED',
            revision = revision + 1,
            updated_at = clock_timestamp()
        WHERE job_id = p_job_id
          AND intent_key = intent_row.intent_key
          AND lifecycle_state = 'CREATE_REQUESTED'
          AND revision = intent_row.revision;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'provisioning intent changed during resource registration'
                USING ERRCODE = '22023';
        END IF;
    END IF;

    RETURN existing.resource_key;
END;
$register_resource_with_intent$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) OWNER TO sandbox_broker_resource_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_resource_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;

GRANT EXECUTE ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) TO sandbox_broker_provisioner;
),
    idempotency_key TEXT NOT NULL
        CHECK (idempotency_key ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'),
    resource_profile_version TEXT NOT NULL
        CHECK (resource_profile_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    policy_version TEXT NOT NULL
        CHECK (policy_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    lifecycle_state TEXT NOT NULL DEFAULT 'INTENT_RECORDED'
        CHECK (lifecycle_state IN (
            'INTENT_RECORDED', 'CREATE_REQUESTED', 'RESOURCE_IDENTIFIED',
            'ACTIVE', 'UNKNOWN'
        )),
    revision BIGINT NOT NULL DEFAULT 0 CHECK (revision >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT sandbox_broker_provisioning_provider_idempotency
        UNIQUE (provider, account_scope, idempotency_key)
);

CREATE INDEX IF NOT EXISTS sandbox_broker_provisioning_intents_state_idx
    ON public.sandbox_broker_provisioning_intents
        (lifecycle_state, updated_at, job_id);

REVOKE ALL PRIVILEGES ON public.sandbox_broker_provisioning_intents
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor, sandbox_broker_provisioner;

GRANT SELECT ON public.sandbox_broker_jobs TO sandbox_broker_resource_owner;
GRANT UPDATE (job_id) ON public.sandbox_broker_jobs
    TO sandbox_broker_resource_owner;
GRANT SELECT, INSERT ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT UPDATE (intent_key)
    ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT UPDATE (lifecycle_state, revision, updated_at)
    ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT USAGE ON SCHEMA public TO sandbox_broker_provisioner;

-- This function durably records the exact provider/account/idempotency tuple
-- before a provider API is called. It is intentionally not a create operation.
CREATE OR REPLACE FUNCTION public.sandbox_broker_record_provisioning_intent(
    p_intent_key TEXT,
    p_job_id TEXT,
    p_provider TEXT,
    p_account_scope TEXT,
    p_idempotency_key TEXT,
    p_resource_profile_version TEXT,
    p_policy_version TEXT
)
RETURNS TEXT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $record_intent$
DECLARE
    job_state TEXT;
    job_tenant TEXT;
    job_fingerprint TEXT;
    job_profile TEXT;
    existing public.sandbox_broker_provisioning_intents%ROWTYPE;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_provider, '') !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
       OR COALESCE(p_account_scope, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_idempotency_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_resource_profile_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'
       OR COALESCE(p_policy_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$' THEN
        RAISE EXCEPTION 'provisioning intent arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT j.state, j.tenant_id, j.request_fingerprint,
           j.record ->> 'resource_profile_version'
      INTO job_state, job_tenant, job_fingerprint, job_profile
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'provisioning intent requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    IF job_profile IS DISTINCT FROM p_resource_profile_version THEN
        RAISE EXCEPTION 'resource profile does not match the admitted job'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO public.sandbox_broker_provisioning_intents (
        intent_key, job_id, tenant_id, request_fingerprint, provider,
        account_scope, idempotency_key, resource_profile_version, policy_version
    )
    VALUES (
        p_intent_key, p_job_id, job_tenant, job_fingerprint, p_provider,
        p_account_scope, p_idempotency_key, p_resource_profile_version, p_policy_version
    )
    ON CONFLICT (job_id) DO NOTHING;

    SELECT * INTO existing
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent identity conflicts with another job or key'
            USING ERRCODE = '23505';
    END IF;

    IF existing.intent_key IS DISTINCT FROM p_intent_key
       OR existing.tenant_id IS DISTINCT FROM job_tenant
       OR existing.request_fingerprint IS DISTINCT FROM job_fingerprint
       OR existing.provider IS DISTINCT FROM p_provider
       OR existing.account_scope IS DISTINCT FROM p_account_scope
       OR existing.idempotency_key IS DISTINCT FROM p_idempotency_key
       OR existing.resource_profile_version IS DISTINCT FROM p_resource_profile_version
       OR existing.policy_version IS DISTINCT FROM p_policy_version THEN
        RAISE EXCEPTION 'provisioning intent replay changed immutable identity'
            USING ERRCODE = '22023';
    END IF;

    RETURN existing.intent_key;
END;
$record_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_get_provisioning_intent(
    p_job_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $get_intent$
DECLARE
    intent_record JSONB;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$' THEN
        RAISE EXCEPTION 'job ID is invalid' USING ERRCODE = '22023';
    END IF;

    SELECT pg_catalog.to_jsonb(i) INTO intent_record
    FROM public.sandbox_broker_provisioning_intents AS i
    WHERE i.job_id = p_job_id;

    RETURN intent_record;
END;
$get_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_mark_create_requested(
    p_job_id TEXT,
    p_intent_key TEXT,
    p_expected_revision BIGINT
)
RETURNS BIGINT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $mark_create_requested$
DECLARE
    job_state TEXT;
    next_revision BIGINT;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 0 THEN
        RAISE EXCEPTION 'create-request transition arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    -- Keep the lock order consistent with intent recording and resource
    -- registration: broker job first, then its provisioning intent.
    SELECT state INTO job_state
    FROM public.sandbox_broker_jobs
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'create request requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_provisioning_intents
    SET lifecycle_state = 'CREATE_REQUESTED',
        revision = revision + 1,
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND intent_key = p_intent_key
      AND lifecycle_state = 'INTENT_RECORDED'
      AND revision = p_expected_revision
    RETURNING revision INTO next_revision;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent state or revision is stale'
            USING ERRCODE = '22023';
    END IF;

    RETURN next_revision;
END;
$mark_create_requested$;

-- Resource registration must consume the durable intent. This replaces the
-- earlier six-argument registration body so no provisioner can bypass the
-- pre-create intent by writing a resource identity directly.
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
AS $register_resource_with_intent$
DECLARE
    job_state TEXT;
    intent_row public.sandbox_broker_provisioning_intents%ROWTYPE;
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

    SELECT * INTO intent_row
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND
       OR intent_row.lifecycle_state NOT IN ('CREATE_REQUESTED', 'RESOURCE_IDENTIFIED')
       OR intent_row.provider IS DISTINCT FROM p_provider
       OR intent_row.account_scope IS DISTINCT FROM p_account_scope
       OR intent_row.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'matching create-requested provisioning intent is required'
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

    IF intent_row.lifecycle_state = 'CREATE_REQUESTED' THEN
        UPDATE public.sandbox_broker_provisioning_intents
        SET lifecycle_state = 'RESOURCE_IDENTIFIED',
            revision = revision + 1,
            updated_at = clock_timestamp()
        WHERE job_id = p_job_id
          AND intent_key = intent_row.intent_key
          AND lifecycle_state = 'CREATE_REQUESTED'
          AND revision = intent_row.revision;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'provisioning intent changed during resource registration'
                USING ERRCODE = '22023';
        END IF;
    END IF;

    RETURN existing.resource_key;
END;
$register_resource_with_intent$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) OWNER TO sandbox_broker_resource_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_resource_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;

GRANT EXECUTE ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) TO sandbox_broker_provisioner;

       OR COALESCE(p_idempotency_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_resource_profile_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'
       OR COALESCE(p_policy_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$' THEN
        RAISE EXCEPTION 'provisioning intent arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT j.state, j.tenant_id, j.request_fingerprint,
           j.record ->> 'resource_profile_version'
      INTO job_state, job_tenant, job_fingerprint, job_profile
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'provisioning intent requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    IF job_profile IS DISTINCT FROM p_resource_profile_version THEN
        RAISE EXCEPTION 'resource profile does not match the admitted job'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO public.sandbox_broker_provisioning_intents (
        intent_key, job_id, tenant_id, request_fingerprint, provider,
        account_scope, idempotency_key, resource_profile_version, policy_version
    )
    VALUES (
        p_intent_key, p_job_id, job_tenant, job_fingerprint, p_provider,
        p_account_scope, p_idempotency_key, p_resource_profile_version, p_policy_version
    )
    ON CONFLICT (job_id) DO NOTHING;

    SELECT * INTO existing
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent identity conflicts with another job or key'
            USING ERRCODE = '23505';
    END IF;

    IF existing.intent_key IS DISTINCT FROM p_intent_key
       OR existing.tenant_id IS DISTINCT FROM job_tenant
       OR existing.request_fingerprint IS DISTINCT FROM job_fingerprint
       OR existing.provider IS DISTINCT FROM p_provider
       OR existing.account_scope IS DISTINCT FROM p_account_scope
       OR existing.idempotency_key IS DISTINCT FROM p_idempotency_key
       OR existing.resource_profile_version IS DISTINCT FROM p_resource_profile_version
       OR existing.policy_version IS DISTINCT FROM p_policy_version THEN
        RAISE EXCEPTION 'provisioning intent replay changed immutable identity'
            USING ERRCODE = '22023';
    END IF;

    RETURN existing.intent_key;
END;
$record_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_get_provisioning_intent(
    p_job_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $get_intent$
DECLARE
    intent_record JSONB;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$' THEN
        RAISE EXCEPTION 'job ID is invalid' USING ERRCODE = '22023';
    END IF;

    SELECT pg_catalog.to_jsonb(i) INTO intent_record
    FROM public.sandbox_broker_provisioning_intents AS i
    WHERE i.job_id = p_job_id;

    RETURN intent_record;
END;
$get_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_mark_create_requested(
    p_job_id TEXT,
    p_intent_key TEXT,
    p_expected_revision BIGINT
)
RETURNS BIGINT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $mark_create_requested$
DECLARE
    job_state TEXT;
    next_revision BIGINT;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 0 THEN
        RAISE EXCEPTION 'create-request transition arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    -- Keep the lock order consistent with intent recording and resource
    -- registration: broker job first, then its provisioning intent.
    SELECT state INTO job_state
    FROM public.sandbox_broker_jobs
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'create request requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_provisioning_intents
    SET lifecycle_state = 'CREATE_REQUESTED',
        revision = revision + 1,
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND intent_key = p_intent_key
      AND lifecycle_state = 'INTENT_RECORDED'
      AND revision = p_expected_revision
    RETURNING revision INTO next_revision;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent state or revision is stale'
            USING ERRCODE = '22023';
    END IF;

    RETURN next_revision;
END;
$mark_create_requested$;

-- Resource registration must consume the durable intent. This replaces the
-- earlier six-argument registration body so no provisioner can bypass the
-- pre-create intent by writing a resource identity directly.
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
AS $register_resource_with_intent$
DECLARE
    job_state TEXT;
    intent_row public.sandbox_broker_provisioning_intents%ROWTYPE;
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

    SELECT * INTO intent_row
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND
       OR intent_row.lifecycle_state NOT IN ('CREATE_REQUESTED', 'RESOURCE_IDENTIFIED')
       OR intent_row.provider IS DISTINCT FROM p_provider
       OR intent_row.account_scope IS DISTINCT FROM p_account_scope
       OR intent_row.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'matching create-requested provisioning intent is required'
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

    IF intent_row.lifecycle_state = 'CREATE_REQUESTED' THEN
        UPDATE public.sandbox_broker_provisioning_intents
        SET lifecycle_state = 'RESOURCE_IDENTIFIED',
            revision = revision + 1,
            updated_at = clock_timestamp()
        WHERE job_id = p_job_id
          AND intent_key = intent_row.intent_key
          AND lifecycle_state = 'CREATE_REQUESTED'
          AND revision = intent_row.revision;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'provisioning intent changed during resource registration'
                USING ERRCODE = '22023';
        END IF;
    END IF;

    RETURN existing.resource_key;
END;
$register_resource_with_intent$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) OWNER TO sandbox_broker_resource_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_resource_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;

GRANT EXECUTE ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) TO sandbox_broker_provisioner;
),
    idempotency_key TEXT NOT NULL
        CHECK (idempotency_key ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'),
    resource_profile_version TEXT NOT NULL
        CHECK (resource_profile_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    policy_version TEXT NOT NULL
        CHECK (policy_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    lifecycle_state TEXT NOT NULL DEFAULT 'INTENT_RECORDED'
        CHECK (lifecycle_state IN (
            'INTENT_RECORDED', 'CREATE_REQUESTED', 'RESOURCE_IDENTIFIED',
            'ACTIVE', 'UNKNOWN'
        )),
    revision BIGINT NOT NULL DEFAULT 0 CHECK (revision >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT sandbox_broker_provisioning_provider_idempotency
        UNIQUE (provider, account_scope, idempotency_key)
);

CREATE INDEX IF NOT EXISTS sandbox_broker_provisioning_intents_state_idx
    ON public.sandbox_broker_provisioning_intents
        (lifecycle_state, updated_at, job_id);

REVOKE ALL PRIVILEGES ON public.sandbox_broker_provisioning_intents
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor, sandbox_broker_provisioner;

GRANT SELECT ON public.sandbox_broker_jobs TO sandbox_broker_resource_owner;
GRANT UPDATE (job_id) ON public.sandbox_broker_jobs
    TO sandbox_broker_resource_owner;
GRANT SELECT, INSERT ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT UPDATE (intent_key)
    ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT UPDATE (lifecycle_state, revision, updated_at)
    ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT USAGE ON SCHEMA public TO sandbox_broker_provisioner;

-- This function durably records the exact provider/account/idempotency tuple
-- before a provider API is called. It is intentionally not a create operation.
CREATE OR REPLACE FUNCTION public.sandbox_broker_record_provisioning_intent(
    p_intent_key TEXT,
    p_job_id TEXT,
    p_provider TEXT,
    p_account_scope TEXT,
    p_idempotency_key TEXT,
    p_resource_profile_version TEXT,
    p_policy_version TEXT
)
RETURNS TEXT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $record_intent$
DECLARE
    job_state TEXT;
    job_tenant TEXT;
    job_fingerprint TEXT;
    job_profile TEXT;
    existing public.sandbox_broker_provisioning_intents%ROWTYPE;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_provider, '') !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
       OR COALESCE(p_account_scope, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_idempotency_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_resource_profile_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'
       OR COALESCE(p_policy_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$' THEN
        RAISE EXCEPTION 'provisioning intent arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT j.state, j.tenant_id, j.request_fingerprint,
           j.record ->> 'resource_profile_version'
      INTO job_state, job_tenant, job_fingerprint, job_profile
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'provisioning intent requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    IF job_profile IS DISTINCT FROM p_resource_profile_version THEN
        RAISE EXCEPTION 'resource profile does not match the admitted job'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO public.sandbox_broker_provisioning_intents (
        intent_key, job_id, tenant_id, request_fingerprint, provider,
        account_scope, idempotency_key, resource_profile_version, policy_version
    )
    VALUES (
        p_intent_key, p_job_id, job_tenant, job_fingerprint, p_provider,
        p_account_scope, p_idempotency_key, p_resource_profile_version, p_policy_version
    )
    ON CONFLICT (job_id) DO NOTHING;

    SELECT * INTO existing
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent identity conflicts with another job or key'
            USING ERRCODE = '23505';
    END IF;

    IF existing.intent_key IS DISTINCT FROM p_intent_key
       OR existing.tenant_id IS DISTINCT FROM job_tenant
       OR existing.request_fingerprint IS DISTINCT FROM job_fingerprint
       OR existing.provider IS DISTINCT FROM p_provider
       OR existing.account_scope IS DISTINCT FROM p_account_scope
       OR existing.idempotency_key IS DISTINCT FROM p_idempotency_key
       OR existing.resource_profile_version IS DISTINCT FROM p_resource_profile_version
       OR existing.policy_version IS DISTINCT FROM p_policy_version THEN
        RAISE EXCEPTION 'provisioning intent replay changed immutable identity'
            USING ERRCODE = '22023';
    END IF;

    RETURN existing.intent_key;
END;
$record_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_get_provisioning_intent(
    p_job_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $get_intent$
DECLARE
    intent_record JSONB;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$' THEN
        RAISE EXCEPTION 'job ID is invalid' USING ERRCODE = '22023';
    END IF;

    SELECT pg_catalog.to_jsonb(i) INTO intent_record
    FROM public.sandbox_broker_provisioning_intents AS i
    WHERE i.job_id = p_job_id;

    RETURN intent_record;
END;
$get_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_mark_create_requested(
    p_job_id TEXT,
    p_intent_key TEXT,
    p_expected_revision BIGINT
)
RETURNS BIGINT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $mark_create_requested$
DECLARE
    job_state TEXT;
    next_revision BIGINT;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 0 THEN
        RAISE EXCEPTION 'create-request transition arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    -- Keep the lock order consistent with intent recording and resource
    -- registration: broker job first, then its provisioning intent.
    SELECT state INTO job_state
    FROM public.sandbox_broker_jobs
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'create request requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_provisioning_intents
    SET lifecycle_state = 'CREATE_REQUESTED',
        revision = revision + 1,
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND intent_key = p_intent_key
      AND lifecycle_state = 'INTENT_RECORDED'
      AND revision = p_expected_revision
    RETURNING revision INTO next_revision;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent state or revision is stale'
            USING ERRCODE = '22023';
    END IF;

    RETURN next_revision;
END;
$mark_create_requested$;

-- Resource registration must consume the durable intent. This replaces the
-- earlier six-argument registration body so no provisioner can bypass the
-- pre-create intent by writing a resource identity directly.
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
AS $register_resource_with_intent$
DECLARE
    job_state TEXT;
    intent_row public.sandbox_broker_provisioning_intents%ROWTYPE;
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

    SELECT * INTO intent_row
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND
       OR intent_row.lifecycle_state NOT IN ('CREATE_REQUESTED', 'RESOURCE_IDENTIFIED')
       OR intent_row.provider IS DISTINCT FROM p_provider
       OR intent_row.account_scope IS DISTINCT FROM p_account_scope
       OR intent_row.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'matching create-requested provisioning intent is required'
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

    IF intent_row.lifecycle_state = 'CREATE_REQUESTED' THEN
        UPDATE public.sandbox_broker_provisioning_intents
        SET lifecycle_state = 'RESOURCE_IDENTIFIED',
            revision = revision + 1,
            updated_at = clock_timestamp()
        WHERE job_id = p_job_id
          AND intent_key = intent_row.intent_key
          AND lifecycle_state = 'CREATE_REQUESTED'
          AND revision = intent_row.revision;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'provisioning intent changed during resource registration'
                USING ERRCODE = '22023';
        END IF;
    END IF;

    RETURN existing.resource_key;
END;
$register_resource_with_intent$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) OWNER TO sandbox_broker_resource_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_resource_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;

GRANT EXECUTE ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) TO sandbox_broker_provisioner;
),
    idempotency_key TEXT NOT NULL
        CHECK (idempotency_key ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'),
    resource_profile_version TEXT NOT NULL
        CHECK (resource_profile_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    policy_version TEXT NOT NULL
        CHECK (policy_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    lifecycle_state TEXT NOT NULL DEFAULT 'INTENT_RECORDED'
        CHECK (lifecycle_state IN (
            'INTENT_RECORDED', 'CREATE_REQUESTED', 'RESOURCE_IDENTIFIED',
            'ACTIVE', 'UNKNOWN'
        )),
    revision BIGINT NOT NULL DEFAULT 0 CHECK (revision >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT sandbox_broker_provisioning_provider_idempotency
        UNIQUE (provider, account_scope, idempotency_key)
);

CREATE INDEX IF NOT EXISTS sandbox_broker_provisioning_intents_state_idx
    ON public.sandbox_broker_provisioning_intents
        (lifecycle_state, updated_at, job_id);

REVOKE ALL PRIVILEGES ON public.sandbox_broker_provisioning_intents
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor, sandbox_broker_provisioner;

GRANT SELECT ON public.sandbox_broker_jobs TO sandbox_broker_resource_owner;
GRANT UPDATE (job_id) ON public.sandbox_broker_jobs
    TO sandbox_broker_resource_owner;
GRANT SELECT, INSERT ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT UPDATE (intent_key)
    ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT UPDATE (lifecycle_state, revision, updated_at)
    ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT USAGE ON SCHEMA public TO sandbox_broker_provisioner;

-- This function durably records the exact provider/account/idempotency tuple
-- before a provider API is called. It is intentionally not a create operation.
CREATE OR REPLACE FUNCTION public.sandbox_broker_record_provisioning_intent(
    p_intent_key TEXT,
    p_job_id TEXT,
    p_provider TEXT,
    p_account_scope TEXT,
    p_idempotency_key TEXT,
    p_resource_profile_version TEXT,
    p_policy_version TEXT
)
RETURNS TEXT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $record_intent$
DECLARE
    job_state TEXT;
    job_tenant TEXT;
    job_fingerprint TEXT;
    job_profile TEXT;
    existing public.sandbox_broker_provisioning_intents%ROWTYPE;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_provider, '') !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
       OR COALESCE(p_account_scope, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}
       OR COALESCE(p_idempotency_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_resource_profile_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'
       OR COALESCE(p_policy_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$' THEN
        RAISE EXCEPTION 'provisioning intent arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT j.state, j.tenant_id, j.request_fingerprint,
           j.record ->> 'resource_profile_version'
      INTO job_state, job_tenant, job_fingerprint, job_profile
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'provisioning intent requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    IF job_profile IS DISTINCT FROM p_resource_profile_version THEN
        RAISE EXCEPTION 'resource profile does not match the admitted job'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO public.sandbox_broker_provisioning_intents (
        intent_key, job_id, tenant_id, request_fingerprint, provider,
        account_scope, idempotency_key, resource_profile_version, policy_version
    )
    VALUES (
        p_intent_key, p_job_id, job_tenant, job_fingerprint, p_provider,
        p_account_scope, p_idempotency_key, p_resource_profile_version, p_policy_version
    )
    ON CONFLICT (job_id) DO NOTHING;

    SELECT * INTO existing
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent identity conflicts with another job or key'
            USING ERRCODE = '23505';
    END IF;

    IF existing.intent_key IS DISTINCT FROM p_intent_key
       OR existing.tenant_id IS DISTINCT FROM job_tenant
       OR existing.request_fingerprint IS DISTINCT FROM job_fingerprint
       OR existing.provider IS DISTINCT FROM p_provider
       OR existing.account_scope IS DISTINCT FROM p_account_scope
       OR existing.idempotency_key IS DISTINCT FROM p_idempotency_key
       OR existing.resource_profile_version IS DISTINCT FROM p_resource_profile_version
       OR existing.policy_version IS DISTINCT FROM p_policy_version THEN
        RAISE EXCEPTION 'provisioning intent replay changed immutable identity'
            USING ERRCODE = '22023';
    END IF;

    RETURN existing.intent_key;
END;
$record_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_get_provisioning_intent(
    p_job_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $get_intent$
DECLARE
    intent_record JSONB;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$' THEN
        RAISE EXCEPTION 'job ID is invalid' USING ERRCODE = '22023';
    END IF;

    SELECT pg_catalog.to_jsonb(i) INTO intent_record
    FROM public.sandbox_broker_provisioning_intents AS i
    WHERE i.job_id = p_job_id;

    RETURN intent_record;
END;
$get_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_mark_create_requested(
    p_job_id TEXT,
    p_intent_key TEXT,
    p_expected_revision BIGINT
)
RETURNS BIGINT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $mark_create_requested$
DECLARE
    job_state TEXT;
    next_revision BIGINT;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 0 THEN
        RAISE EXCEPTION 'create-request transition arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    -- Keep the lock order consistent with intent recording and resource
    -- registration: broker job first, then its provisioning intent.
    SELECT state INTO job_state
    FROM public.sandbox_broker_jobs
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'create request requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_provisioning_intents
    SET lifecycle_state = 'CREATE_REQUESTED',
        revision = revision + 1,
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND intent_key = p_intent_key
      AND lifecycle_state = 'INTENT_RECORDED'
      AND revision = p_expected_revision
    RETURNING revision INTO next_revision;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent state or revision is stale'
            USING ERRCODE = '22023';
    END IF;

    RETURN next_revision;
END;
$mark_create_requested$;

-- Resource registration must consume the durable intent. This replaces the
-- earlier six-argument registration body so no provisioner can bypass the
-- pre-create intent by writing a resource identity directly.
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
AS $register_resource_with_intent$
DECLARE
    job_state TEXT;
    intent_row public.sandbox_broker_provisioning_intents%ROWTYPE;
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

    SELECT * INTO intent_row
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND
       OR intent_row.lifecycle_state NOT IN ('CREATE_REQUESTED', 'RESOURCE_IDENTIFIED')
       OR intent_row.provider IS DISTINCT FROM p_provider
       OR intent_row.account_scope IS DISTINCT FROM p_account_scope
       OR intent_row.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'matching create-requested provisioning intent is required'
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

    IF intent_row.lifecycle_state = 'CREATE_REQUESTED' THEN
        UPDATE public.sandbox_broker_provisioning_intents
        SET lifecycle_state = 'RESOURCE_IDENTIFIED',
            revision = revision + 1,
            updated_at = clock_timestamp()
        WHERE job_id = p_job_id
          AND intent_key = intent_row.intent_key
          AND lifecycle_state = 'CREATE_REQUESTED'
          AND revision = intent_row.revision;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'provisioning intent changed during resource registration'
                USING ERRCODE = '22023';
        END IF;
    END IF;

    RETURN existing.resource_key;
END;
$register_resource_with_intent$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) OWNER TO sandbox_broker_resource_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_resource_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;

GRANT EXECUTE ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) TO sandbox_broker_provisioner;
),
    idempotency_key TEXT NOT NULL
        CHECK (idempotency_key ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'),
    resource_profile_version TEXT NOT NULL
        CHECK (resource_profile_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    policy_version TEXT NOT NULL
        CHECK (policy_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    lifecycle_state TEXT NOT NULL DEFAULT 'INTENT_RECORDED'
        CHECK (lifecycle_state IN (
            'INTENT_RECORDED', 'CREATE_REQUESTED', 'RESOURCE_IDENTIFIED',
            'ACTIVE', 'UNKNOWN'
        )),
    revision BIGINT NOT NULL DEFAULT 0 CHECK (revision >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT sandbox_broker_provisioning_provider_idempotency
        UNIQUE (provider, account_scope, idempotency_key)
);

CREATE INDEX IF NOT EXISTS sandbox_broker_provisioning_intents_state_idx
    ON public.sandbox_broker_provisioning_intents
        (lifecycle_state, updated_at, job_id);

REVOKE ALL PRIVILEGES ON public.sandbox_broker_provisioning_intents
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor, sandbox_broker_provisioner;

GRANT SELECT ON public.sandbox_broker_jobs TO sandbox_broker_resource_owner;
GRANT UPDATE (job_id) ON public.sandbox_broker_jobs
    TO sandbox_broker_resource_owner;
GRANT SELECT, INSERT ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT UPDATE (intent_key)
    ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT UPDATE (lifecycle_state, revision, updated_at)
    ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT USAGE ON SCHEMA public TO sandbox_broker_provisioner;

-- This function durably records the exact provider/account/idempotency tuple
-- before a provider API is called. It is intentionally not a create operation.
CREATE OR REPLACE FUNCTION public.sandbox_broker_record_provisioning_intent(
    p_intent_key TEXT,
    p_job_id TEXT,
    p_provider TEXT,
    p_account_scope TEXT,
    p_idempotency_key TEXT,
    p_resource_profile_version TEXT,
    p_policy_version TEXT
)
RETURNS TEXT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $record_intent$
DECLARE
    job_state TEXT;
    job_tenant TEXT;
    job_fingerprint TEXT;
    job_profile TEXT;
    existing public.sandbox_broker_provisioning_intents%ROWTYPE;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_provider, '') !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
       OR COALESCE(p_account_scope, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_idempotency_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_resource_profile_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'
       OR COALESCE(p_policy_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$' THEN
        RAISE EXCEPTION 'provisioning intent arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT j.state, j.tenant_id, j.request_fingerprint,
           j.record ->> 'resource_profile_version'
      INTO job_state, job_tenant, job_fingerprint, job_profile
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'provisioning intent requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    IF job_profile IS DISTINCT FROM p_resource_profile_version THEN
        RAISE EXCEPTION 'resource profile does not match the admitted job'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO public.sandbox_broker_provisioning_intents (
        intent_key, job_id, tenant_id, request_fingerprint, provider,
        account_scope, idempotency_key, resource_profile_version, policy_version
    )
    VALUES (
        p_intent_key, p_job_id, job_tenant, job_fingerprint, p_provider,
        p_account_scope, p_idempotency_key, p_resource_profile_version, p_policy_version
    )
    ON CONFLICT (job_id) DO NOTHING;

    SELECT * INTO existing
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent identity conflicts with another job or key'
            USING ERRCODE = '23505';
    END IF;

    IF existing.intent_key IS DISTINCT FROM p_intent_key
       OR existing.tenant_id IS DISTINCT FROM job_tenant
       OR existing.request_fingerprint IS DISTINCT FROM job_fingerprint
       OR existing.provider IS DISTINCT FROM p_provider
       OR existing.account_scope IS DISTINCT FROM p_account_scope
       OR existing.idempotency_key IS DISTINCT FROM p_idempotency_key
       OR existing.resource_profile_version IS DISTINCT FROM p_resource_profile_version
       OR existing.policy_version IS DISTINCT FROM p_policy_version THEN
        RAISE EXCEPTION 'provisioning intent replay changed immutable identity'
            USING ERRCODE = '22023';
    END IF;

    RETURN existing.intent_key;
END;
$record_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_get_provisioning_intent(
    p_job_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $get_intent$
DECLARE
    intent_record JSONB;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$' THEN
        RAISE EXCEPTION 'job ID is invalid' USING ERRCODE = '22023';
    END IF;

    SELECT pg_catalog.to_jsonb(i) INTO intent_record
    FROM public.sandbox_broker_provisioning_intents AS i
    WHERE i.job_id = p_job_id;

    RETURN intent_record;
END;
$get_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_mark_create_requested(
    p_job_id TEXT,
    p_intent_key TEXT,
    p_expected_revision BIGINT
)
RETURNS BIGINT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $mark_create_requested$
DECLARE
    job_state TEXT;
    next_revision BIGINT;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 0 THEN
        RAISE EXCEPTION 'create-request transition arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    -- Keep the lock order consistent with intent recording and resource
    -- registration: broker job first, then its provisioning intent.
    SELECT state INTO job_state
    FROM public.sandbox_broker_jobs
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'create request requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_provisioning_intents
    SET lifecycle_state = 'CREATE_REQUESTED',
        revision = revision + 1,
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND intent_key = p_intent_key
      AND lifecycle_state = 'INTENT_RECORDED'
      AND revision = p_expected_revision
    RETURNING revision INTO next_revision;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent state or revision is stale'
            USING ERRCODE = '22023';
    END IF;

    RETURN next_revision;
END;
$mark_create_requested$;

-- Resource registration must consume the durable intent. This replaces the
-- earlier six-argument registration body so no provisioner can bypass the
-- pre-create intent by writing a resource identity directly.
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
AS $register_resource_with_intent$
DECLARE
    job_state TEXT;
    intent_row public.sandbox_broker_provisioning_intents%ROWTYPE;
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

    SELECT * INTO intent_row
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND
       OR intent_row.lifecycle_state NOT IN ('CREATE_REQUESTED', 'RESOURCE_IDENTIFIED')
       OR intent_row.provider IS DISTINCT FROM p_provider
       OR intent_row.account_scope IS DISTINCT FROM p_account_scope
       OR intent_row.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'matching create-requested provisioning intent is required'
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

    IF intent_row.lifecycle_state = 'CREATE_REQUESTED' THEN
        UPDATE public.sandbox_broker_provisioning_intents
        SET lifecycle_state = 'RESOURCE_IDENTIFIED',
            revision = revision + 1,
            updated_at = clock_timestamp()
        WHERE job_id = p_job_id
          AND intent_key = intent_row.intent_key
          AND lifecycle_state = 'CREATE_REQUESTED'
          AND revision = intent_row.revision;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'provisioning intent changed during resource registration'
                USING ERRCODE = '22023';
        END IF;
    END IF;

    RETURN existing.resource_key;
END;
$register_resource_with_intent$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) OWNER TO sandbox_broker_resource_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_resource_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;

GRANT EXECUTE ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) TO sandbox_broker_provisioner;

       OR COALESCE(p_idempotency_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_resource_profile_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'
       OR COALESCE(p_policy_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$' THEN
        RAISE EXCEPTION 'provisioning intent arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT j.state, j.tenant_id, j.request_fingerprint,
           j.record ->> 'resource_profile_version'
      INTO job_state, job_tenant, job_fingerprint, job_profile
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'provisioning intent requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    IF job_profile IS DISTINCT FROM p_resource_profile_version THEN
        RAISE EXCEPTION 'resource profile does not match the admitted job'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO public.sandbox_broker_provisioning_intents (
        intent_key, job_id, tenant_id, request_fingerprint, provider,
        account_scope, idempotency_key, resource_profile_version, policy_version
    )
    VALUES (
        p_intent_key, p_job_id, job_tenant, job_fingerprint, p_provider,
        p_account_scope, p_idempotency_key, p_resource_profile_version, p_policy_version
    )
    ON CONFLICT (job_id) DO NOTHING;

    SELECT * INTO existing
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent identity conflicts with another job or key'
            USING ERRCODE = '23505';
    END IF;

    IF existing.intent_key IS DISTINCT FROM p_intent_key
       OR existing.tenant_id IS DISTINCT FROM job_tenant
       OR existing.request_fingerprint IS DISTINCT FROM job_fingerprint
       OR existing.provider IS DISTINCT FROM p_provider
       OR existing.account_scope IS DISTINCT FROM p_account_scope
       OR existing.idempotency_key IS DISTINCT FROM p_idempotency_key
       OR existing.resource_profile_version IS DISTINCT FROM p_resource_profile_version
       OR existing.policy_version IS DISTINCT FROM p_policy_version THEN
        RAISE EXCEPTION 'provisioning intent replay changed immutable identity'
            USING ERRCODE = '22023';
    END IF;

    RETURN existing.intent_key;
END;
$record_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_get_provisioning_intent(
    p_job_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $get_intent$
DECLARE
    intent_record JSONB;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$' THEN
        RAISE EXCEPTION 'job ID is invalid' USING ERRCODE = '22023';
    END IF;

    SELECT pg_catalog.to_jsonb(i) INTO intent_record
    FROM public.sandbox_broker_provisioning_intents AS i
    WHERE i.job_id = p_job_id;

    RETURN intent_record;
END;
$get_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_mark_create_requested(
    p_job_id TEXT,
    p_intent_key TEXT,
    p_expected_revision BIGINT
)
RETURNS BIGINT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $mark_create_requested$
DECLARE
    job_state TEXT;
    next_revision BIGINT;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 0 THEN
        RAISE EXCEPTION 'create-request transition arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    -- Keep the lock order consistent with intent recording and resource
    -- registration: broker job first, then its provisioning intent.
    SELECT state INTO job_state
    FROM public.sandbox_broker_jobs
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'create request requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_provisioning_intents
    SET lifecycle_state = 'CREATE_REQUESTED',
        revision = revision + 1,
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND intent_key = p_intent_key
      AND lifecycle_state = 'INTENT_RECORDED'
      AND revision = p_expected_revision
    RETURNING revision INTO next_revision;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent state or revision is stale'
            USING ERRCODE = '22023';
    END IF;

    RETURN next_revision;
END;
$mark_create_requested$;

-- Resource registration must consume the durable intent. This replaces the
-- earlier six-argument registration body so no provisioner can bypass the
-- pre-create intent by writing a resource identity directly.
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
AS $register_resource_with_intent$
DECLARE
    job_state TEXT;
    intent_row public.sandbox_broker_provisioning_intents%ROWTYPE;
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

    SELECT * INTO intent_row
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND
       OR intent_row.lifecycle_state NOT IN ('CREATE_REQUESTED', 'RESOURCE_IDENTIFIED')
       OR intent_row.provider IS DISTINCT FROM p_provider
       OR intent_row.account_scope IS DISTINCT FROM p_account_scope
       OR intent_row.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'matching create-requested provisioning intent is required'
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

    IF intent_row.lifecycle_state = 'CREATE_REQUESTED' THEN
        UPDATE public.sandbox_broker_provisioning_intents
        SET lifecycle_state = 'RESOURCE_IDENTIFIED',
            revision = revision + 1,
            updated_at = clock_timestamp()
        WHERE job_id = p_job_id
          AND intent_key = intent_row.intent_key
          AND lifecycle_state = 'CREATE_REQUESTED'
          AND revision = intent_row.revision;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'provisioning intent changed during resource registration'
                USING ERRCODE = '22023';
        END IF;
    END IF;

    RETURN existing.resource_key;
END;
$register_resource_with_intent$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) OWNER TO sandbox_broker_resource_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_resource_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;

GRANT EXECUTE ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) TO sandbox_broker_provisioner;
),
    idempotency_key TEXT NOT NULL
        CHECK (idempotency_key ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'),
    resource_profile_version TEXT NOT NULL
        CHECK (resource_profile_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    policy_version TEXT NOT NULL
        CHECK (policy_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    lifecycle_state TEXT NOT NULL DEFAULT 'INTENT_RECORDED'
        CHECK (lifecycle_state IN (
            'INTENT_RECORDED', 'CREATE_REQUESTED', 'RESOURCE_IDENTIFIED',
            'ACTIVE', 'UNKNOWN'
        )),
    revision BIGINT NOT NULL DEFAULT 0 CHECK (revision >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT sandbox_broker_provisioning_provider_idempotency
        UNIQUE (provider, account_scope, idempotency_key)
);

CREATE INDEX IF NOT EXISTS sandbox_broker_provisioning_intents_state_idx
    ON public.sandbox_broker_provisioning_intents
        (lifecycle_state, updated_at, job_id);

REVOKE ALL PRIVILEGES ON public.sandbox_broker_provisioning_intents
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor, sandbox_broker_provisioner;

GRANT SELECT ON public.sandbox_broker_jobs TO sandbox_broker_resource_owner;
GRANT UPDATE (job_id) ON public.sandbox_broker_jobs
    TO sandbox_broker_resource_owner;
GRANT SELECT, INSERT ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT UPDATE (intent_key)
    ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT UPDATE (lifecycle_state, revision, updated_at)
    ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT USAGE ON SCHEMA public TO sandbox_broker_provisioner;

-- This function durably records the exact provider/account/idempotency tuple
-- before a provider API is called. It is intentionally not a create operation.
CREATE OR REPLACE FUNCTION public.sandbox_broker_record_provisioning_intent(
    p_intent_key TEXT,
    p_job_id TEXT,
    p_provider TEXT,
    p_account_scope TEXT,
    p_idempotency_key TEXT,
    p_resource_profile_version TEXT,
    p_policy_version TEXT
)
RETURNS TEXT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $record_intent$
DECLARE
    job_state TEXT;
    job_tenant TEXT;
    job_fingerprint TEXT;
    job_profile TEXT;
    existing public.sandbox_broker_provisioning_intents%ROWTYPE;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_provider, '') !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
       OR COALESCE(p_account_scope, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_idempotency_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_resource_profile_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'
       OR COALESCE(p_policy_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$' THEN
        RAISE EXCEPTION 'provisioning intent arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT j.state, j.tenant_id, j.request_fingerprint,
           j.record ->> 'resource_profile_version'
      INTO job_state, job_tenant, job_fingerprint, job_profile
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'provisioning intent requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    IF job_profile IS DISTINCT FROM p_resource_profile_version THEN
        RAISE EXCEPTION 'resource profile does not match the admitted job'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO public.sandbox_broker_provisioning_intents (
        intent_key, job_id, tenant_id, request_fingerprint, provider,
        account_scope, idempotency_key, resource_profile_version, policy_version
    )
    VALUES (
        p_intent_key, p_job_id, job_tenant, job_fingerprint, p_provider,
        p_account_scope, p_idempotency_key, p_resource_profile_version, p_policy_version
    )
    ON CONFLICT (job_id) DO NOTHING;

    SELECT * INTO existing
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent identity conflicts with another job or key'
            USING ERRCODE = '23505';
    END IF;

    IF existing.intent_key IS DISTINCT FROM p_intent_key
       OR existing.tenant_id IS DISTINCT FROM job_tenant
       OR existing.request_fingerprint IS DISTINCT FROM job_fingerprint
       OR existing.provider IS DISTINCT FROM p_provider
       OR existing.account_scope IS DISTINCT FROM p_account_scope
       OR existing.idempotency_key IS DISTINCT FROM p_idempotency_key
       OR existing.resource_profile_version IS DISTINCT FROM p_resource_profile_version
       OR existing.policy_version IS DISTINCT FROM p_policy_version THEN
        RAISE EXCEPTION 'provisioning intent replay changed immutable identity'
            USING ERRCODE = '22023';
    END IF;

    RETURN existing.intent_key;
END;
$record_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_get_provisioning_intent(
    p_job_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $get_intent$
DECLARE
    intent_record JSONB;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$' THEN
        RAISE EXCEPTION 'job ID is invalid' USING ERRCODE = '22023';
    END IF;

    SELECT pg_catalog.to_jsonb(i) INTO intent_record
    FROM public.sandbox_broker_provisioning_intents AS i
    WHERE i.job_id = p_job_id;

    RETURN intent_record;
END;
$get_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_mark_create_requested(
    p_job_id TEXT,
    p_intent_key TEXT,
    p_expected_revision BIGINT
)
RETURNS BIGINT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $mark_create_requested$
DECLARE
    job_state TEXT;
    next_revision BIGINT;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 0 THEN
        RAISE EXCEPTION 'create-request transition arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    -- Keep the lock order consistent with intent recording and resource
    -- registration: broker job first, then its provisioning intent.
    SELECT state INTO job_state
    FROM public.sandbox_broker_jobs
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'create request requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_provisioning_intents
    SET lifecycle_state = 'CREATE_REQUESTED',
        revision = revision + 1,
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND intent_key = p_intent_key
      AND lifecycle_state = 'INTENT_RECORDED'
      AND revision = p_expected_revision
    RETURNING revision INTO next_revision;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent state or revision is stale'
            USING ERRCODE = '22023';
    END IF;

    RETURN next_revision;
END;
$mark_create_requested$;

-- Resource registration must consume the durable intent. This replaces the
-- earlier six-argument registration body so no provisioner can bypass the
-- pre-create intent by writing a resource identity directly.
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
AS $register_resource_with_intent$
DECLARE
    job_state TEXT;
    intent_row public.sandbox_broker_provisioning_intents%ROWTYPE;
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

    SELECT * INTO intent_row
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND
       OR intent_row.lifecycle_state NOT IN ('CREATE_REQUESTED', 'RESOURCE_IDENTIFIED')
       OR intent_row.provider IS DISTINCT FROM p_provider
       OR intent_row.account_scope IS DISTINCT FROM p_account_scope
       OR intent_row.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'matching create-requested provisioning intent is required'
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

    IF intent_row.lifecycle_state = 'CREATE_REQUESTED' THEN
        UPDATE public.sandbox_broker_provisioning_intents
        SET lifecycle_state = 'RESOURCE_IDENTIFIED',
            revision = revision + 1,
            updated_at = clock_timestamp()
        WHERE job_id = p_job_id
          AND intent_key = intent_row.intent_key
          AND lifecycle_state = 'CREATE_REQUESTED'
          AND revision = intent_row.revision;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'provisioning intent changed during resource registration'
                USING ERRCODE = '22023';
        END IF;
    END IF;

    RETURN existing.resource_key;
END;
$register_resource_with_intent$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) OWNER TO sandbox_broker_resource_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_resource_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;

GRANT EXECUTE ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) TO sandbox_broker_provisioner;
),
    idempotency_key TEXT NOT NULL
        CHECK (idempotency_key ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'),
    resource_profile_version TEXT NOT NULL
        CHECK (resource_profile_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    policy_version TEXT NOT NULL
        CHECK (policy_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    lifecycle_state TEXT NOT NULL DEFAULT 'INTENT_RECORDED'
        CHECK (lifecycle_state IN (
            'INTENT_RECORDED', 'CREATE_REQUESTED', 'RESOURCE_IDENTIFIED',
            'ACTIVE', 'UNKNOWN'
        )),
    revision BIGINT NOT NULL DEFAULT 0 CHECK (revision >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT sandbox_broker_provisioning_provider_idempotency
        UNIQUE (provider, account_scope, idempotency_key)
);

CREATE INDEX IF NOT EXISTS sandbox_broker_provisioning_intents_state_idx
    ON public.sandbox_broker_provisioning_intents
        (lifecycle_state, updated_at, job_id);

REVOKE ALL PRIVILEGES ON public.sandbox_broker_provisioning_intents
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor, sandbox_broker_provisioner;

GRANT SELECT ON public.sandbox_broker_jobs TO sandbox_broker_resource_owner;
GRANT UPDATE (job_id) ON public.sandbox_broker_jobs
    TO sandbox_broker_resource_owner;
GRANT SELECT, INSERT ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT UPDATE (intent_key)
    ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT UPDATE (lifecycle_state, revision, updated_at)
    ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT USAGE ON SCHEMA public TO sandbox_broker_provisioner;

-- This function durably records the exact provider/account/idempotency tuple
-- before a provider API is called. It is intentionally not a create operation.
CREATE OR REPLACE FUNCTION public.sandbox_broker_record_provisioning_intent(
    p_intent_key TEXT,
    p_job_id TEXT,
    p_provider TEXT,
    p_account_scope TEXT,
    p_idempotency_key TEXT,
    p_resource_profile_version TEXT,
    p_policy_version TEXT
)
RETURNS TEXT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $record_intent$
DECLARE
    job_state TEXT;
    job_tenant TEXT;
    job_fingerprint TEXT;
    job_profile TEXT;
    existing public.sandbox_broker_provisioning_intents%ROWTYPE;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_provider, '') !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
       OR COALESCE(p_account_scope, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}
       OR COALESCE(p_idempotency_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_resource_profile_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'
       OR COALESCE(p_policy_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$' THEN
        RAISE EXCEPTION 'provisioning intent arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT j.state, j.tenant_id, j.request_fingerprint,
           j.record ->> 'resource_profile_version'
      INTO job_state, job_tenant, job_fingerprint, job_profile
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'provisioning intent requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    IF job_profile IS DISTINCT FROM p_resource_profile_version THEN
        RAISE EXCEPTION 'resource profile does not match the admitted job'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO public.sandbox_broker_provisioning_intents (
        intent_key, job_id, tenant_id, request_fingerprint, provider,
        account_scope, idempotency_key, resource_profile_version, policy_version
    )
    VALUES (
        p_intent_key, p_job_id, job_tenant, job_fingerprint, p_provider,
        p_account_scope, p_idempotency_key, p_resource_profile_version, p_policy_version
    )
    ON CONFLICT (job_id) DO NOTHING;

    SELECT * INTO existing
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent identity conflicts with another job or key'
            USING ERRCODE = '23505';
    END IF;

    IF existing.intent_key IS DISTINCT FROM p_intent_key
       OR existing.tenant_id IS DISTINCT FROM job_tenant
       OR existing.request_fingerprint IS DISTINCT FROM job_fingerprint
       OR existing.provider IS DISTINCT FROM p_provider
       OR existing.account_scope IS DISTINCT FROM p_account_scope
       OR existing.idempotency_key IS DISTINCT FROM p_idempotency_key
       OR existing.resource_profile_version IS DISTINCT FROM p_resource_profile_version
       OR existing.policy_version IS DISTINCT FROM p_policy_version THEN
        RAISE EXCEPTION 'provisioning intent replay changed immutable identity'
            USING ERRCODE = '22023';
    END IF;

    RETURN existing.intent_key;
END;
$record_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_get_provisioning_intent(
    p_job_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $get_intent$
DECLARE
    intent_record JSONB;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$' THEN
        RAISE EXCEPTION 'job ID is invalid' USING ERRCODE = '22023';
    END IF;

    SELECT pg_catalog.to_jsonb(i) INTO intent_record
    FROM public.sandbox_broker_provisioning_intents AS i
    WHERE i.job_id = p_job_id;

    RETURN intent_record;
END;
$get_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_mark_create_requested(
    p_job_id TEXT,
    p_intent_key TEXT,
    p_expected_revision BIGINT
)
RETURNS BIGINT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $mark_create_requested$
DECLARE
    job_state TEXT;
    next_revision BIGINT;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 0 THEN
        RAISE EXCEPTION 'create-request transition arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    -- Keep the lock order consistent with intent recording and resource
    -- registration: broker job first, then its provisioning intent.
    SELECT state INTO job_state
    FROM public.sandbox_broker_jobs
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'create request requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_provisioning_intents
    SET lifecycle_state = 'CREATE_REQUESTED',
        revision = revision + 1,
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND intent_key = p_intent_key
      AND lifecycle_state = 'INTENT_RECORDED'
      AND revision = p_expected_revision
    RETURNING revision INTO next_revision;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent state or revision is stale'
            USING ERRCODE = '22023';
    END IF;

    RETURN next_revision;
END;
$mark_create_requested$;

-- Resource registration must consume the durable intent. This replaces the
-- earlier six-argument registration body so no provisioner can bypass the
-- pre-create intent by writing a resource identity directly.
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
AS $register_resource_with_intent$
DECLARE
    job_state TEXT;
    intent_row public.sandbox_broker_provisioning_intents%ROWTYPE;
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

    SELECT * INTO intent_row
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND
       OR intent_row.lifecycle_state NOT IN ('CREATE_REQUESTED', 'RESOURCE_IDENTIFIED')
       OR intent_row.provider IS DISTINCT FROM p_provider
       OR intent_row.account_scope IS DISTINCT FROM p_account_scope
       OR intent_row.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'matching create-requested provisioning intent is required'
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

    IF intent_row.lifecycle_state = 'CREATE_REQUESTED' THEN
        UPDATE public.sandbox_broker_provisioning_intents
        SET lifecycle_state = 'RESOURCE_IDENTIFIED',
            revision = revision + 1,
            updated_at = clock_timestamp()
        WHERE job_id = p_job_id
          AND intent_key = intent_row.intent_key
          AND lifecycle_state = 'CREATE_REQUESTED'
          AND revision = intent_row.revision;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'provisioning intent changed during resource registration'
                USING ERRCODE = '22023';
        END IF;
    END IF;

    RETURN existing.resource_key;
END;
$register_resource_with_intent$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) OWNER TO sandbox_broker_resource_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_resource_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;

GRANT EXECUTE ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) TO sandbox_broker_provisioner;
),
    idempotency_key TEXT NOT NULL
        CHECK (idempotency_key ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'),
    resource_profile_version TEXT NOT NULL
        CHECK (resource_profile_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    policy_version TEXT NOT NULL
        CHECK (policy_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    lifecycle_state TEXT NOT NULL DEFAULT 'INTENT_RECORDED'
        CHECK (lifecycle_state IN (
            'INTENT_RECORDED', 'CREATE_REQUESTED', 'RESOURCE_IDENTIFIED',
            'ACTIVE', 'UNKNOWN'
        )),
    revision BIGINT NOT NULL DEFAULT 0 CHECK (revision >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT sandbox_broker_provisioning_provider_idempotency
        UNIQUE (provider, account_scope, idempotency_key)
);

CREATE INDEX IF NOT EXISTS sandbox_broker_provisioning_intents_state_idx
    ON public.sandbox_broker_provisioning_intents
        (lifecycle_state, updated_at, job_id);

REVOKE ALL PRIVILEGES ON public.sandbox_broker_provisioning_intents
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor, sandbox_broker_provisioner;

GRANT SELECT ON public.sandbox_broker_jobs TO sandbox_broker_resource_owner;
GRANT UPDATE (job_id) ON public.sandbox_broker_jobs
    TO sandbox_broker_resource_owner;
GRANT SELECT, INSERT ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT UPDATE (intent_key)
    ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT UPDATE (lifecycle_state, revision, updated_at)
    ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT USAGE ON SCHEMA public TO sandbox_broker_provisioner;

-- This function durably records the exact provider/account/idempotency tuple
-- before a provider API is called. It is intentionally not a create operation.
CREATE OR REPLACE FUNCTION public.sandbox_broker_record_provisioning_intent(
    p_intent_key TEXT,
    p_job_id TEXT,
    p_provider TEXT,
    p_account_scope TEXT,
    p_idempotency_key TEXT,
    p_resource_profile_version TEXT,
    p_policy_version TEXT
)
RETURNS TEXT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $record_intent$
DECLARE
    job_state TEXT;
    job_tenant TEXT;
    job_fingerprint TEXT;
    job_profile TEXT;
    existing public.sandbox_broker_provisioning_intents%ROWTYPE;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_provider, '') !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
       OR COALESCE(p_account_scope, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_idempotency_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_resource_profile_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'
       OR COALESCE(p_policy_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$' THEN
        RAISE EXCEPTION 'provisioning intent arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT j.state, j.tenant_id, j.request_fingerprint,
           j.record ->> 'resource_profile_version'
      INTO job_state, job_tenant, job_fingerprint, job_profile
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'provisioning intent requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    IF job_profile IS DISTINCT FROM p_resource_profile_version THEN
        RAISE EXCEPTION 'resource profile does not match the admitted job'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO public.sandbox_broker_provisioning_intents (
        intent_key, job_id, tenant_id, request_fingerprint, provider,
        account_scope, idempotency_key, resource_profile_version, policy_version
    )
    VALUES (
        p_intent_key, p_job_id, job_tenant, job_fingerprint, p_provider,
        p_account_scope, p_idempotency_key, p_resource_profile_version, p_policy_version
    )
    ON CONFLICT (job_id) DO NOTHING;

    SELECT * INTO existing
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent identity conflicts with another job or key'
            USING ERRCODE = '23505';
    END IF;

    IF existing.intent_key IS DISTINCT FROM p_intent_key
       OR existing.tenant_id IS DISTINCT FROM job_tenant
       OR existing.request_fingerprint IS DISTINCT FROM job_fingerprint
       OR existing.provider IS DISTINCT FROM p_provider
       OR existing.account_scope IS DISTINCT FROM p_account_scope
       OR existing.idempotency_key IS DISTINCT FROM p_idempotency_key
       OR existing.resource_profile_version IS DISTINCT FROM p_resource_profile_version
       OR existing.policy_version IS DISTINCT FROM p_policy_version THEN
        RAISE EXCEPTION 'provisioning intent replay changed immutable identity'
            USING ERRCODE = '22023';
    END IF;

    RETURN existing.intent_key;
END;
$record_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_get_provisioning_intent(
    p_job_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $get_intent$
DECLARE
    intent_record JSONB;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$' THEN
        RAISE EXCEPTION 'job ID is invalid' USING ERRCODE = '22023';
    END IF;

    SELECT pg_catalog.to_jsonb(i) INTO intent_record
    FROM public.sandbox_broker_provisioning_intents AS i
    WHERE i.job_id = p_job_id;

    RETURN intent_record;
END;
$get_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_mark_create_requested(
    p_job_id TEXT,
    p_intent_key TEXT,
    p_expected_revision BIGINT
)
RETURNS BIGINT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $mark_create_requested$
DECLARE
    job_state TEXT;
    next_revision BIGINT;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 0 THEN
        RAISE EXCEPTION 'create-request transition arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    -- Keep the lock order consistent with intent recording and resource
    -- registration: broker job first, then its provisioning intent.
    SELECT state INTO job_state
    FROM public.sandbox_broker_jobs
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'create request requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_provisioning_intents
    SET lifecycle_state = 'CREATE_REQUESTED',
        revision = revision + 1,
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND intent_key = p_intent_key
      AND lifecycle_state = 'INTENT_RECORDED'
      AND revision = p_expected_revision
    RETURNING revision INTO next_revision;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent state or revision is stale'
            USING ERRCODE = '22023';
    END IF;

    RETURN next_revision;
END;
$mark_create_requested$;

-- Resource registration must consume the durable intent. This replaces the
-- earlier six-argument registration body so no provisioner can bypass the
-- pre-create intent by writing a resource identity directly.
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
AS $register_resource_with_intent$
DECLARE
    job_state TEXT;
    intent_row public.sandbox_broker_provisioning_intents%ROWTYPE;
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

    SELECT * INTO intent_row
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND
       OR intent_row.lifecycle_state NOT IN ('CREATE_REQUESTED', 'RESOURCE_IDENTIFIED')
       OR intent_row.provider IS DISTINCT FROM p_provider
       OR intent_row.account_scope IS DISTINCT FROM p_account_scope
       OR intent_row.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'matching create-requested provisioning intent is required'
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

    IF intent_row.lifecycle_state = 'CREATE_REQUESTED' THEN
        UPDATE public.sandbox_broker_provisioning_intents
        SET lifecycle_state = 'RESOURCE_IDENTIFIED',
            revision = revision + 1,
            updated_at = clock_timestamp()
        WHERE job_id = p_job_id
          AND intent_key = intent_row.intent_key
          AND lifecycle_state = 'CREATE_REQUESTED'
          AND revision = intent_row.revision;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'provisioning intent changed during resource registration'
                USING ERRCODE = '22023';
        END IF;
    END IF;

    RETURN existing.resource_key;
END;
$register_resource_with_intent$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) OWNER TO sandbox_broker_resource_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_resource_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;

GRANT EXECUTE ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) TO sandbox_broker_provisioner;

       OR COALESCE(p_idempotency_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_resource_profile_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'
       OR COALESCE(p_policy_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$' THEN
        RAISE EXCEPTION 'provisioning intent arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT j.state, j.tenant_id, j.request_fingerprint,
           j.record ->> 'resource_profile_version'
      INTO job_state, job_tenant, job_fingerprint, job_profile
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'provisioning intent requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    IF job_profile IS DISTINCT FROM p_resource_profile_version THEN
        RAISE EXCEPTION 'resource profile does not match the admitted job'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO public.sandbox_broker_provisioning_intents (
        intent_key, job_id, tenant_id, request_fingerprint, provider,
        account_scope, idempotency_key, resource_profile_version, policy_version
    )
    VALUES (
        p_intent_key, p_job_id, job_tenant, job_fingerprint, p_provider,
        p_account_scope, p_idempotency_key, p_resource_profile_version, p_policy_version
    )
    ON CONFLICT (job_id) DO NOTHING;

    SELECT * INTO existing
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent identity conflicts with another job or key'
            USING ERRCODE = '23505';
    END IF;

    IF existing.intent_key IS DISTINCT FROM p_intent_key
       OR existing.tenant_id IS DISTINCT FROM job_tenant
       OR existing.request_fingerprint IS DISTINCT FROM job_fingerprint
       OR existing.provider IS DISTINCT FROM p_provider
       OR existing.account_scope IS DISTINCT FROM p_account_scope
       OR existing.idempotency_key IS DISTINCT FROM p_idempotency_key
       OR existing.resource_profile_version IS DISTINCT FROM p_resource_profile_version
       OR existing.policy_version IS DISTINCT FROM p_policy_version THEN
        RAISE EXCEPTION 'provisioning intent replay changed immutable identity'
            USING ERRCODE = '22023';
    END IF;

    RETURN existing.intent_key;
END;
$record_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_get_provisioning_intent(
    p_job_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $get_intent$
DECLARE
    intent_record JSONB;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$' THEN
        RAISE EXCEPTION 'job ID is invalid' USING ERRCODE = '22023';
    END IF;

    SELECT pg_catalog.to_jsonb(i) INTO intent_record
    FROM public.sandbox_broker_provisioning_intents AS i
    WHERE i.job_id = p_job_id;

    RETURN intent_record;
END;
$get_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_mark_create_requested(
    p_job_id TEXT,
    p_intent_key TEXT,
    p_expected_revision BIGINT
)
RETURNS BIGINT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $mark_create_requested$
DECLARE
    job_state TEXT;
    next_revision BIGINT;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 0 THEN
        RAISE EXCEPTION 'create-request transition arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    -- Keep the lock order consistent with intent recording and resource
    -- registration: broker job first, then its provisioning intent.
    SELECT state INTO job_state
    FROM public.sandbox_broker_jobs
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'create request requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_provisioning_intents
    SET lifecycle_state = 'CREATE_REQUESTED',
        revision = revision + 1,
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND intent_key = p_intent_key
      AND lifecycle_state = 'INTENT_RECORDED'
      AND revision = p_expected_revision
    RETURNING revision INTO next_revision;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent state or revision is stale'
            USING ERRCODE = '22023';
    END IF;

    RETURN next_revision;
END;
$mark_create_requested$;

-- Resource registration must consume the durable intent. This replaces the
-- earlier six-argument registration body so no provisioner can bypass the
-- pre-create intent by writing a resource identity directly.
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
AS $register_resource_with_intent$
DECLARE
    job_state TEXT;
    intent_row public.sandbox_broker_provisioning_intents%ROWTYPE;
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

    SELECT * INTO intent_row
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND
       OR intent_row.lifecycle_state NOT IN ('CREATE_REQUESTED', 'RESOURCE_IDENTIFIED')
       OR intent_row.provider IS DISTINCT FROM p_provider
       OR intent_row.account_scope IS DISTINCT FROM p_account_scope
       OR intent_row.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'matching create-requested provisioning intent is required'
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

    IF intent_row.lifecycle_state = 'CREATE_REQUESTED' THEN
        UPDATE public.sandbox_broker_provisioning_intents
        SET lifecycle_state = 'RESOURCE_IDENTIFIED',
            revision = revision + 1,
            updated_at = clock_timestamp()
        WHERE job_id = p_job_id
          AND intent_key = intent_row.intent_key
          AND lifecycle_state = 'CREATE_REQUESTED'
          AND revision = intent_row.revision;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'provisioning intent changed during resource registration'
                USING ERRCODE = '22023';
        END IF;
    END IF;

    RETURN existing.resource_key;
END;
$register_resource_with_intent$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) OWNER TO sandbox_broker_resource_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_resource_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;

GRANT EXECUTE ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) TO sandbox_broker_provisioner;
),
    idempotency_key TEXT NOT NULL
        CHECK (idempotency_key ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'),
    resource_profile_version TEXT NOT NULL
        CHECK (resource_profile_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    policy_version TEXT NOT NULL
        CHECK (policy_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    lifecycle_state TEXT NOT NULL DEFAULT 'INTENT_RECORDED'
        CHECK (lifecycle_state IN (
            'INTENT_RECORDED', 'CREATE_REQUESTED', 'RESOURCE_IDENTIFIED',
            'ACTIVE', 'UNKNOWN'
        )),
    revision BIGINT NOT NULL DEFAULT 0 CHECK (revision >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT sandbox_broker_provisioning_provider_idempotency
        UNIQUE (provider, account_scope, idempotency_key)
);

CREATE INDEX IF NOT EXISTS sandbox_broker_provisioning_intents_state_idx
    ON public.sandbox_broker_provisioning_intents
        (lifecycle_state, updated_at, job_id);

REVOKE ALL PRIVILEGES ON public.sandbox_broker_provisioning_intents
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor, sandbox_broker_provisioner;

GRANT SELECT ON public.sandbox_broker_jobs TO sandbox_broker_resource_owner;
GRANT UPDATE (job_id) ON public.sandbox_broker_jobs
    TO sandbox_broker_resource_owner;
GRANT SELECT, INSERT ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT UPDATE (intent_key)
    ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT UPDATE (lifecycle_state, revision, updated_at)
    ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT USAGE ON SCHEMA public TO sandbox_broker_provisioner;

-- This function durably records the exact provider/account/idempotency tuple
-- before a provider API is called. It is intentionally not a create operation.
CREATE OR REPLACE FUNCTION public.sandbox_broker_record_provisioning_intent(
    p_intent_key TEXT,
    p_job_id TEXT,
    p_provider TEXT,
    p_account_scope TEXT,
    p_idempotency_key TEXT,
    p_resource_profile_version TEXT,
    p_policy_version TEXT
)
RETURNS TEXT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $record_intent$
DECLARE
    job_state TEXT;
    job_tenant TEXT;
    job_fingerprint TEXT;
    job_profile TEXT;
    existing public.sandbox_broker_provisioning_intents%ROWTYPE;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_provider, '') !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
       OR COALESCE(p_account_scope, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_idempotency_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_resource_profile_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'
       OR COALESCE(p_policy_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$' THEN
        RAISE EXCEPTION 'provisioning intent arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT j.state, j.tenant_id, j.request_fingerprint,
           j.record ->> 'resource_profile_version'
      INTO job_state, job_tenant, job_fingerprint, job_profile
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'provisioning intent requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    IF job_profile IS DISTINCT FROM p_resource_profile_version THEN
        RAISE EXCEPTION 'resource profile does not match the admitted job'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO public.sandbox_broker_provisioning_intents (
        intent_key, job_id, tenant_id, request_fingerprint, provider,
        account_scope, idempotency_key, resource_profile_version, policy_version
    )
    VALUES (
        p_intent_key, p_job_id, job_tenant, job_fingerprint, p_provider,
        p_account_scope, p_idempotency_key, p_resource_profile_version, p_policy_version
    )
    ON CONFLICT (job_id) DO NOTHING;

    SELECT * INTO existing
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent identity conflicts with another job or key'
            USING ERRCODE = '23505';
    END IF;

    IF existing.intent_key IS DISTINCT FROM p_intent_key
       OR existing.tenant_id IS DISTINCT FROM job_tenant
       OR existing.request_fingerprint IS DISTINCT FROM job_fingerprint
       OR existing.provider IS DISTINCT FROM p_provider
       OR existing.account_scope IS DISTINCT FROM p_account_scope
       OR existing.idempotency_key IS DISTINCT FROM p_idempotency_key
       OR existing.resource_profile_version IS DISTINCT FROM p_resource_profile_version
       OR existing.policy_version IS DISTINCT FROM p_policy_version THEN
        RAISE EXCEPTION 'provisioning intent replay changed immutable identity'
            USING ERRCODE = '22023';
    END IF;

    RETURN existing.intent_key;
END;
$record_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_get_provisioning_intent(
    p_job_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $get_intent$
DECLARE
    intent_record JSONB;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$' THEN
        RAISE EXCEPTION 'job ID is invalid' USING ERRCODE = '22023';
    END IF;

    SELECT pg_catalog.to_jsonb(i) INTO intent_record
    FROM public.sandbox_broker_provisioning_intents AS i
    WHERE i.job_id = p_job_id;

    RETURN intent_record;
END;
$get_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_mark_create_requested(
    p_job_id TEXT,
    p_intent_key TEXT,
    p_expected_revision BIGINT
)
RETURNS BIGINT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $mark_create_requested$
DECLARE
    job_state TEXT;
    next_revision BIGINT;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 0 THEN
        RAISE EXCEPTION 'create-request transition arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    -- Keep the lock order consistent with intent recording and resource
    -- registration: broker job first, then its provisioning intent.
    SELECT state INTO job_state
    FROM public.sandbox_broker_jobs
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'create request requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_provisioning_intents
    SET lifecycle_state = 'CREATE_REQUESTED',
        revision = revision + 1,
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND intent_key = p_intent_key
      AND lifecycle_state = 'INTENT_RECORDED'
      AND revision = p_expected_revision
    RETURNING revision INTO next_revision;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent state or revision is stale'
            USING ERRCODE = '22023';
    END IF;

    RETURN next_revision;
END;
$mark_create_requested$;

-- Resource registration must consume the durable intent. This replaces the
-- earlier six-argument registration body so no provisioner can bypass the
-- pre-create intent by writing a resource identity directly.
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
AS $register_resource_with_intent$
DECLARE
    job_state TEXT;
    intent_row public.sandbox_broker_provisioning_intents%ROWTYPE;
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

    SELECT * INTO intent_row
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND
       OR intent_row.lifecycle_state NOT IN ('CREATE_REQUESTED', 'RESOURCE_IDENTIFIED')
       OR intent_row.provider IS DISTINCT FROM p_provider
       OR intent_row.account_scope IS DISTINCT FROM p_account_scope
       OR intent_row.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'matching create-requested provisioning intent is required'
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

    IF intent_row.lifecycle_state = 'CREATE_REQUESTED' THEN
        UPDATE public.sandbox_broker_provisioning_intents
        SET lifecycle_state = 'RESOURCE_IDENTIFIED',
            revision = revision + 1,
            updated_at = clock_timestamp()
        WHERE job_id = p_job_id
          AND intent_key = intent_row.intent_key
          AND lifecycle_state = 'CREATE_REQUESTED'
          AND revision = intent_row.revision;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'provisioning intent changed during resource registration'
                USING ERRCODE = '22023';
        END IF;
    END IF;

    RETURN existing.resource_key;
END;
$register_resource_with_intent$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) OWNER TO sandbox_broker_resource_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_resource_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;

GRANT EXECUTE ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) TO sandbox_broker_provisioner;
),
    idempotency_key TEXT NOT NULL
        CHECK (idempotency_key ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'),
    resource_profile_version TEXT NOT NULL
        CHECK (resource_profile_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    policy_version TEXT NOT NULL
        CHECK (policy_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    lifecycle_state TEXT NOT NULL DEFAULT 'INTENT_RECORDED'
        CHECK (lifecycle_state IN (
            'INTENT_RECORDED', 'CREATE_REQUESTED', 'RESOURCE_IDENTIFIED',
            'ACTIVE', 'UNKNOWN'
        )),
    revision BIGINT NOT NULL DEFAULT 0 CHECK (revision >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT sandbox_broker_provisioning_provider_idempotency
        UNIQUE (provider, account_scope, idempotency_key)
);

CREATE INDEX IF NOT EXISTS sandbox_broker_provisioning_intents_state_idx
    ON public.sandbox_broker_provisioning_intents
        (lifecycle_state, updated_at, job_id);

REVOKE ALL PRIVILEGES ON public.sandbox_broker_provisioning_intents
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor, sandbox_broker_provisioner;

GRANT SELECT ON public.sandbox_broker_jobs TO sandbox_broker_resource_owner;
GRANT UPDATE (job_id) ON public.sandbox_broker_jobs
    TO sandbox_broker_resource_owner;
GRANT SELECT, INSERT ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT UPDATE (intent_key)
    ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT UPDATE (lifecycle_state, revision, updated_at)
    ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT USAGE ON SCHEMA public TO sandbox_broker_provisioner;

-- This function durably records the exact provider/account/idempotency tuple
-- before a provider API is called. It is intentionally not a create operation.
CREATE OR REPLACE FUNCTION public.sandbox_broker_record_provisioning_intent(
    p_intent_key TEXT,
    p_job_id TEXT,
    p_provider TEXT,
    p_account_scope TEXT,
    p_idempotency_key TEXT,
    p_resource_profile_version TEXT,
    p_policy_version TEXT
)
RETURNS TEXT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $record_intent$
DECLARE
    job_state TEXT;
    job_tenant TEXT;
    job_fingerprint TEXT;
    job_profile TEXT;
    existing public.sandbox_broker_provisioning_intents%ROWTYPE;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_provider, '') !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
       OR COALESCE(p_account_scope, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}
       OR COALESCE(p_idempotency_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_resource_profile_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'
       OR COALESCE(p_policy_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$' THEN
        RAISE EXCEPTION 'provisioning intent arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT j.state, j.tenant_id, j.request_fingerprint,
           j.record ->> 'resource_profile_version'
      INTO job_state, job_tenant, job_fingerprint, job_profile
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'provisioning intent requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    IF job_profile IS DISTINCT FROM p_resource_profile_version THEN
        RAISE EXCEPTION 'resource profile does not match the admitted job'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO public.sandbox_broker_provisioning_intents (
        intent_key, job_id, tenant_id, request_fingerprint, provider,
        account_scope, idempotency_key, resource_profile_version, policy_version
    )
    VALUES (
        p_intent_key, p_job_id, job_tenant, job_fingerprint, p_provider,
        p_account_scope, p_idempotency_key, p_resource_profile_version, p_policy_version
    )
    ON CONFLICT (job_id) DO NOTHING;

    SELECT * INTO existing
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent identity conflicts with another job or key'
            USING ERRCODE = '23505';
    END IF;

    IF existing.intent_key IS DISTINCT FROM p_intent_key
       OR existing.tenant_id IS DISTINCT FROM job_tenant
       OR existing.request_fingerprint IS DISTINCT FROM job_fingerprint
       OR existing.provider IS DISTINCT FROM p_provider
       OR existing.account_scope IS DISTINCT FROM p_account_scope
       OR existing.idempotency_key IS DISTINCT FROM p_idempotency_key
       OR existing.resource_profile_version IS DISTINCT FROM p_resource_profile_version
       OR existing.policy_version IS DISTINCT FROM p_policy_version THEN
        RAISE EXCEPTION 'provisioning intent replay changed immutable identity'
            USING ERRCODE = '22023';
    END IF;

    RETURN existing.intent_key;
END;
$record_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_get_provisioning_intent(
    p_job_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $get_intent$
DECLARE
    intent_record JSONB;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$' THEN
        RAISE EXCEPTION 'job ID is invalid' USING ERRCODE = '22023';
    END IF;

    SELECT pg_catalog.to_jsonb(i) INTO intent_record
    FROM public.sandbox_broker_provisioning_intents AS i
    WHERE i.job_id = p_job_id;

    RETURN intent_record;
END;
$get_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_mark_create_requested(
    p_job_id TEXT,
    p_intent_key TEXT,
    p_expected_revision BIGINT
)
RETURNS BIGINT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $mark_create_requested$
DECLARE
    job_state TEXT;
    next_revision BIGINT;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 0 THEN
        RAISE EXCEPTION 'create-request transition arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    -- Keep the lock order consistent with intent recording and resource
    -- registration: broker job first, then its provisioning intent.
    SELECT state INTO job_state
    FROM public.sandbox_broker_jobs
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'create request requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_provisioning_intents
    SET lifecycle_state = 'CREATE_REQUESTED',
        revision = revision + 1,
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND intent_key = p_intent_key
      AND lifecycle_state = 'INTENT_RECORDED'
      AND revision = p_expected_revision
    RETURNING revision INTO next_revision;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent state or revision is stale'
            USING ERRCODE = '22023';
    END IF;

    RETURN next_revision;
END;
$mark_create_requested$;

-- Resource registration must consume the durable intent. This replaces the
-- earlier six-argument registration body so no provisioner can bypass the
-- pre-create intent by writing a resource identity directly.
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
AS $register_resource_with_intent$
DECLARE
    job_state TEXT;
    intent_row public.sandbox_broker_provisioning_intents%ROWTYPE;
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

    SELECT * INTO intent_row
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND
       OR intent_row.lifecycle_state NOT IN ('CREATE_REQUESTED', 'RESOURCE_IDENTIFIED')
       OR intent_row.provider IS DISTINCT FROM p_provider
       OR intent_row.account_scope IS DISTINCT FROM p_account_scope
       OR intent_row.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'matching create-requested provisioning intent is required'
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

    IF intent_row.lifecycle_state = 'CREATE_REQUESTED' THEN
        UPDATE public.sandbox_broker_provisioning_intents
        SET lifecycle_state = 'RESOURCE_IDENTIFIED',
            revision = revision + 1,
            updated_at = clock_timestamp()
        WHERE job_id = p_job_id
          AND intent_key = intent_row.intent_key
          AND lifecycle_state = 'CREATE_REQUESTED'
          AND revision = intent_row.revision;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'provisioning intent changed during resource registration'
                USING ERRCODE = '22023';
        END IF;
    END IF;

    RETURN existing.resource_key;
END;
$register_resource_with_intent$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) OWNER TO sandbox_broker_resource_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_resource_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;

GRANT EXECUTE ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) TO sandbox_broker_provisioner;
),
    idempotency_key TEXT NOT NULL
        CHECK (idempotency_key ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'),
    resource_profile_version TEXT NOT NULL
        CHECK (resource_profile_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    policy_version TEXT NOT NULL
        CHECK (policy_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    lifecycle_state TEXT NOT NULL DEFAULT 'INTENT_RECORDED'
        CHECK (lifecycle_state IN (
            'INTENT_RECORDED', 'CREATE_REQUESTED', 'RESOURCE_IDENTIFIED',
            'ACTIVE', 'UNKNOWN'
        )),
    revision BIGINT NOT NULL DEFAULT 0 CHECK (revision >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT sandbox_broker_provisioning_provider_idempotency
        UNIQUE (provider, account_scope, idempotency_key)
);

CREATE INDEX IF NOT EXISTS sandbox_broker_provisioning_intents_state_idx
    ON public.sandbox_broker_provisioning_intents
        (lifecycle_state, updated_at, job_id);

REVOKE ALL PRIVILEGES ON public.sandbox_broker_provisioning_intents
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor, sandbox_broker_provisioner;

GRANT SELECT ON public.sandbox_broker_jobs TO sandbox_broker_resource_owner;
GRANT UPDATE (job_id) ON public.sandbox_broker_jobs
    TO sandbox_broker_resource_owner;
GRANT SELECT, INSERT ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT UPDATE (intent_key)
    ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT UPDATE (lifecycle_state, revision, updated_at)
    ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT USAGE ON SCHEMA public TO sandbox_broker_provisioner;

-- This function durably records the exact provider/account/idempotency tuple
-- before a provider API is called. It is intentionally not a create operation.
CREATE OR REPLACE FUNCTION public.sandbox_broker_record_provisioning_intent(
    p_intent_key TEXT,
    p_job_id TEXT,
    p_provider TEXT,
    p_account_scope TEXT,
    p_idempotency_key TEXT,
    p_resource_profile_version TEXT,
    p_policy_version TEXT
)
RETURNS TEXT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $record_intent$
DECLARE
    job_state TEXT;
    job_tenant TEXT;
    job_fingerprint TEXT;
    job_profile TEXT;
    existing public.sandbox_broker_provisioning_intents%ROWTYPE;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_provider, '') !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
       OR COALESCE(p_account_scope, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_idempotency_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_resource_profile_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'
       OR COALESCE(p_policy_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$' THEN
        RAISE EXCEPTION 'provisioning intent arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT j.state, j.tenant_id, j.request_fingerprint,
           j.record ->> 'resource_profile_version'
      INTO job_state, job_tenant, job_fingerprint, job_profile
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'provisioning intent requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    IF job_profile IS DISTINCT FROM p_resource_profile_version THEN
        RAISE EXCEPTION 'resource profile does not match the admitted job'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO public.sandbox_broker_provisioning_intents (
        intent_key, job_id, tenant_id, request_fingerprint, provider,
        account_scope, idempotency_key, resource_profile_version, policy_version
    )
    VALUES (
        p_intent_key, p_job_id, job_tenant, job_fingerprint, p_provider,
        p_account_scope, p_idempotency_key, p_resource_profile_version, p_policy_version
    )
    ON CONFLICT (job_id) DO NOTHING;

    SELECT * INTO existing
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent identity conflicts with another job or key'
            USING ERRCODE = '23505';
    END IF;

    IF existing.intent_key IS DISTINCT FROM p_intent_key
       OR existing.tenant_id IS DISTINCT FROM job_tenant
       OR existing.request_fingerprint IS DISTINCT FROM job_fingerprint
       OR existing.provider IS DISTINCT FROM p_provider
       OR existing.account_scope IS DISTINCT FROM p_account_scope
       OR existing.idempotency_key IS DISTINCT FROM p_idempotency_key
       OR existing.resource_profile_version IS DISTINCT FROM p_resource_profile_version
       OR existing.policy_version IS DISTINCT FROM p_policy_version THEN
        RAISE EXCEPTION 'provisioning intent replay changed immutable identity'
            USING ERRCODE = '22023';
    END IF;

    RETURN existing.intent_key;
END;
$record_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_get_provisioning_intent(
    p_job_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $get_intent$
DECLARE
    intent_record JSONB;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$' THEN
        RAISE EXCEPTION 'job ID is invalid' USING ERRCODE = '22023';
    END IF;

    SELECT pg_catalog.to_jsonb(i) INTO intent_record
    FROM public.sandbox_broker_provisioning_intents AS i
    WHERE i.job_id = p_job_id;

    RETURN intent_record;
END;
$get_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_mark_create_requested(
    p_job_id TEXT,
    p_intent_key TEXT,
    p_expected_revision BIGINT
)
RETURNS BIGINT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $mark_create_requested$
DECLARE
    job_state TEXT;
    next_revision BIGINT;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 0 THEN
        RAISE EXCEPTION 'create-request transition arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    -- Keep the lock order consistent with intent recording and resource
    -- registration: broker job first, then its provisioning intent.
    SELECT state INTO job_state
    FROM public.sandbox_broker_jobs
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'create request requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_provisioning_intents
    SET lifecycle_state = 'CREATE_REQUESTED',
        revision = revision + 1,
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND intent_key = p_intent_key
      AND lifecycle_state = 'INTENT_RECORDED'
      AND revision = p_expected_revision
    RETURNING revision INTO next_revision;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent state or revision is stale'
            USING ERRCODE = '22023';
    END IF;

    RETURN next_revision;
END;
$mark_create_requested$;

-- Resource registration must consume the durable intent. This replaces the
-- earlier six-argument registration body so no provisioner can bypass the
-- pre-create intent by writing a resource identity directly.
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
AS $register_resource_with_intent$
DECLARE
    job_state TEXT;
    intent_row public.sandbox_broker_provisioning_intents%ROWTYPE;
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

    SELECT * INTO intent_row
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND
       OR intent_row.lifecycle_state NOT IN ('CREATE_REQUESTED', 'RESOURCE_IDENTIFIED')
       OR intent_row.provider IS DISTINCT FROM p_provider
       OR intent_row.account_scope IS DISTINCT FROM p_account_scope
       OR intent_row.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'matching create-requested provisioning intent is required'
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

    IF intent_row.lifecycle_state = 'CREATE_REQUESTED' THEN
        UPDATE public.sandbox_broker_provisioning_intents
        SET lifecycle_state = 'RESOURCE_IDENTIFIED',
            revision = revision + 1,
            updated_at = clock_timestamp()
        WHERE job_id = p_job_id
          AND intent_key = intent_row.intent_key
          AND lifecycle_state = 'CREATE_REQUESTED'
          AND revision = intent_row.revision;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'provisioning intent changed during resource registration'
                USING ERRCODE = '22023';
        END IF;
    END IF;

    RETURN existing.resource_key;
END;
$register_resource_with_intent$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) OWNER TO sandbox_broker_resource_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_resource_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;

GRANT EXECUTE ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) TO sandbox_broker_provisioner;

       OR COALESCE(p_idempotency_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_resource_profile_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'
       OR COALESCE(p_policy_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$' THEN
        RAISE EXCEPTION 'provisioning intent arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT j.state, j.tenant_id, j.request_fingerprint,
           j.record ->> 'resource_profile_version'
      INTO job_state, job_tenant, job_fingerprint, job_profile
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'provisioning intent requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    IF job_profile IS DISTINCT FROM p_resource_profile_version THEN
        RAISE EXCEPTION 'resource profile does not match the admitted job'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO public.sandbox_broker_provisioning_intents (
        intent_key, job_id, tenant_id, request_fingerprint, provider,
        account_scope, idempotency_key, resource_profile_version, policy_version
    )
    VALUES (
        p_intent_key, p_job_id, job_tenant, job_fingerprint, p_provider,
        p_account_scope, p_idempotency_key, p_resource_profile_version, p_policy_version
    )
    ON CONFLICT (job_id) DO NOTHING;

    SELECT * INTO existing
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent identity conflicts with another job or key'
            USING ERRCODE = '23505';
    END IF;

    IF existing.intent_key IS DISTINCT FROM p_intent_key
       OR existing.tenant_id IS DISTINCT FROM job_tenant
       OR existing.request_fingerprint IS DISTINCT FROM job_fingerprint
       OR existing.provider IS DISTINCT FROM p_provider
       OR existing.account_scope IS DISTINCT FROM p_account_scope
       OR existing.idempotency_key IS DISTINCT FROM p_idempotency_key
       OR existing.resource_profile_version IS DISTINCT FROM p_resource_profile_version
       OR existing.policy_version IS DISTINCT FROM p_policy_version THEN
        RAISE EXCEPTION 'provisioning intent replay changed immutable identity'
            USING ERRCODE = '22023';
    END IF;

    RETURN existing.intent_key;
END;
$record_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_get_provisioning_intent(
    p_job_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $get_intent$
DECLARE
    intent_record JSONB;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$' THEN
        RAISE EXCEPTION 'job ID is invalid' USING ERRCODE = '22023';
    END IF;

    SELECT pg_catalog.to_jsonb(i) INTO intent_record
    FROM public.sandbox_broker_provisioning_intents AS i
    WHERE i.job_id = p_job_id;

    RETURN intent_record;
END;
$get_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_mark_create_requested(
    p_job_id TEXT,
    p_intent_key TEXT,
    p_expected_revision BIGINT
)
RETURNS BIGINT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $mark_create_requested$
DECLARE
    job_state TEXT;
    next_revision BIGINT;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 0 THEN
        RAISE EXCEPTION 'create-request transition arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    -- Keep the lock order consistent with intent recording and resource
    -- registration: broker job first, then its provisioning intent.
    SELECT state INTO job_state
    FROM public.sandbox_broker_jobs
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'create request requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_provisioning_intents
    SET lifecycle_state = 'CREATE_REQUESTED',
        revision = revision + 1,
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND intent_key = p_intent_key
      AND lifecycle_state = 'INTENT_RECORDED'
      AND revision = p_expected_revision
    RETURNING revision INTO next_revision;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent state or revision is stale'
            USING ERRCODE = '22023';
    END IF;

    RETURN next_revision;
END;
$mark_create_requested$;

-- Resource registration must consume the durable intent. This replaces the
-- earlier six-argument registration body so no provisioner can bypass the
-- pre-create intent by writing a resource identity directly.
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
AS $register_resource_with_intent$
DECLARE
    job_state TEXT;
    intent_row public.sandbox_broker_provisioning_intents%ROWTYPE;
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

    SELECT * INTO intent_row
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND
       OR intent_row.lifecycle_state NOT IN ('CREATE_REQUESTED', 'RESOURCE_IDENTIFIED')
       OR intent_row.provider IS DISTINCT FROM p_provider
       OR intent_row.account_scope IS DISTINCT FROM p_account_scope
       OR intent_row.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'matching create-requested provisioning intent is required'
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

    IF intent_row.lifecycle_state = 'CREATE_REQUESTED' THEN
        UPDATE public.sandbox_broker_provisioning_intents
        SET lifecycle_state = 'RESOURCE_IDENTIFIED',
            revision = revision + 1,
            updated_at = clock_timestamp()
        WHERE job_id = p_job_id
          AND intent_key = intent_row.intent_key
          AND lifecycle_state = 'CREATE_REQUESTED'
          AND revision = intent_row.revision;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'provisioning intent changed during resource registration'
                USING ERRCODE = '22023';
        END IF;
    END IF;

    RETURN existing.resource_key;
END;
$register_resource_with_intent$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) OWNER TO sandbox_broker_resource_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_resource_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;

GRANT EXECUTE ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) TO sandbox_broker_provisioner;
),
    idempotency_key TEXT NOT NULL
        CHECK (idempotency_key ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'),
    resource_profile_version TEXT NOT NULL
        CHECK (resource_profile_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    policy_version TEXT NOT NULL
        CHECK (policy_version ~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'),
    lifecycle_state TEXT NOT NULL DEFAULT 'INTENT_RECORDED'
        CHECK (lifecycle_state IN (
            'INTENT_RECORDED', 'CREATE_REQUESTED', 'RESOURCE_IDENTIFIED',
            'ACTIVE', 'UNKNOWN'
        )),
    revision BIGINT NOT NULL DEFAULT 0 CHECK (revision >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT sandbox_broker_provisioning_provider_idempotency
        UNIQUE (provider, account_scope, idempotency_key)
);

CREATE INDEX IF NOT EXISTS sandbox_broker_provisioning_intents_state_idx
    ON public.sandbox_broker_provisioning_intents
        (lifecycle_state, updated_at, job_id);

REVOKE ALL PRIVILEGES ON public.sandbox_broker_provisioning_intents
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor, sandbox_broker_provisioner;

GRANT SELECT ON public.sandbox_broker_jobs TO sandbox_broker_resource_owner;
GRANT UPDATE (job_id) ON public.sandbox_broker_jobs
    TO sandbox_broker_resource_owner;
GRANT SELECT, INSERT ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT UPDATE (intent_key)
    ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT UPDATE (lifecycle_state, revision, updated_at)
    ON public.sandbox_broker_provisioning_intents
    TO sandbox_broker_resource_owner;
GRANT USAGE ON SCHEMA public TO sandbox_broker_provisioner;

-- This function durably records the exact provider/account/idempotency tuple
-- before a provider API is called. It is intentionally not a create operation.
CREATE OR REPLACE FUNCTION public.sandbox_broker_record_provisioning_intent(
    p_intent_key TEXT,
    p_job_id TEXT,
    p_provider TEXT,
    p_account_scope TEXT,
    p_idempotency_key TEXT,
    p_resource_profile_version TEXT,
    p_policy_version TEXT
)
RETURNS TEXT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $record_intent$
DECLARE
    job_state TEXT;
    job_tenant TEXT;
    job_fingerprint TEXT;
    job_profile TEXT;
    existing public.sandbox_broker_provisioning_intents%ROWTYPE;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_provider, '') !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
       OR COALESCE(p_account_scope, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_idempotency_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_resource_profile_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$'
       OR COALESCE(p_policy_version, '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$' THEN
        RAISE EXCEPTION 'provisioning intent arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT j.state, j.tenant_id, j.request_fingerprint,
           j.record ->> 'resource_profile_version'
      INTO job_state, job_tenant, job_fingerprint, job_profile
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'provisioning intent requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    IF job_profile IS DISTINCT FROM p_resource_profile_version THEN
        RAISE EXCEPTION 'resource profile does not match the admitted job'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO public.sandbox_broker_provisioning_intents (
        intent_key, job_id, tenant_id, request_fingerprint, provider,
        account_scope, idempotency_key, resource_profile_version, policy_version
    )
    VALUES (
        p_intent_key, p_job_id, job_tenant, job_fingerprint, p_provider,
        p_account_scope, p_idempotency_key, p_resource_profile_version, p_policy_version
    )
    ON CONFLICT (job_id) DO NOTHING;

    SELECT * INTO existing
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent identity conflicts with another job or key'
            USING ERRCODE = '23505';
    END IF;

    IF existing.intent_key IS DISTINCT FROM p_intent_key
       OR existing.tenant_id IS DISTINCT FROM job_tenant
       OR existing.request_fingerprint IS DISTINCT FROM job_fingerprint
       OR existing.provider IS DISTINCT FROM p_provider
       OR existing.account_scope IS DISTINCT FROM p_account_scope
       OR existing.idempotency_key IS DISTINCT FROM p_idempotency_key
       OR existing.resource_profile_version IS DISTINCT FROM p_resource_profile_version
       OR existing.policy_version IS DISTINCT FROM p_policy_version THEN
        RAISE EXCEPTION 'provisioning intent replay changed immutable identity'
            USING ERRCODE = '22023';
    END IF;

    RETURN existing.intent_key;
END;
$record_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_get_provisioning_intent(
    p_job_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $get_intent$
DECLARE
    intent_record JSONB;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$' THEN
        RAISE EXCEPTION 'job ID is invalid' USING ERRCODE = '22023';
    END IF;

    SELECT pg_catalog.to_jsonb(i) INTO intent_record
    FROM public.sandbox_broker_provisioning_intents AS i
    WHERE i.job_id = p_job_id;

    RETURN intent_record;
END;
$get_intent$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_mark_create_requested(
    p_job_id TEXT,
    p_intent_key TEXT,
    p_expected_revision BIGINT
)
RETURNS BIGINT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $mark_create_requested$
DECLARE
    job_state TEXT;
    next_revision BIGINT;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 0 THEN
        RAISE EXCEPTION 'create-request transition arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    -- Keep the lock order consistent with intent recording and resource
    -- registration: broker job first, then its provisioning intent.
    SELECT state INTO job_state
    FROM public.sandbox_broker_jobs
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'create request requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_provisioning_intents
    SET lifecycle_state = 'CREATE_REQUESTED',
        revision = revision + 1,
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND intent_key = p_intent_key
      AND lifecycle_state = 'INTENT_RECORDED'
      AND revision = p_expected_revision
    RETURNING revision INTO next_revision;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioning intent state or revision is stale'
            USING ERRCODE = '22023';
    END IF;

    RETURN next_revision;
END;
$mark_create_requested$;

-- Resource registration must consume the durable intent. This replaces the
-- earlier six-argument registration body so no provisioner can bypass the
-- pre-create intent by writing a resource identity directly.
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
AS $register_resource_with_intent$
DECLARE
    job_state TEXT;
    intent_row public.sandbox_broker_provisioning_intents%ROWTYPE;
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

    SELECT * INTO intent_row
    FROM public.sandbox_broker_provisioning_intents
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND
       OR intent_row.lifecycle_state NOT IN ('CREATE_REQUESTED', 'RESOURCE_IDENTIFIED')
       OR intent_row.provider IS DISTINCT FROM p_provider
       OR intent_row.account_scope IS DISTINCT FROM p_account_scope
       OR intent_row.idempotency_key IS DISTINCT FROM p_idempotency_key THEN
        RAISE EXCEPTION 'matching create-requested provisioning intent is required'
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

    IF intent_row.lifecycle_state = 'CREATE_REQUESTED' THEN
        UPDATE public.sandbox_broker_provisioning_intents
        SET lifecycle_state = 'RESOURCE_IDENTIFIED',
            revision = revision + 1,
            updated_at = clock_timestamp()
        WHERE job_id = p_job_id
          AND intent_key = intent_row.intent_key
          AND lifecycle_state = 'CREATE_REQUESTED'
          AND revision = intent_row.revision;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'provisioning intent changed during resource registration'
                USING ERRCODE = '22023';
        END IF;
    END IF;

    RETURN existing.resource_key;
END;
$register_resource_with_intent$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    OWNER TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) OWNER TO sandbox_broker_resource_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_resource_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
     sandbox_broker_supervisor;

GRANT EXECUTE ON FUNCTION public.sandbox_broker_record_provisioning_intent(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
) TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    TO sandbox_broker_provisioner;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_mark_create_requested(
    TEXT, TEXT, BIGINT
) TO sandbox_broker_provisioner;
