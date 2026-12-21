-- Fence new provisioning work when a tenant has requested cancellation.
-- An already-issued CREATE_REQUESTED intent remains reclaimable for reconciliation
-- so a resource created before the cancellation can still be registered for cleanup.
-- This migration changes only broker metadata; it never calls a provider.

CREATE OR REPLACE FUNCTION public.sandbox_broker_claim_provisioning_intent(
    p_provisioner_id TEXT,
    p_lease_token_hash TEXT,
    p_lease_seconds INTEGER DEFAULT 60
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $claim_provisioning_with_reconciliation_flag$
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
      AND (j.cancel_requested = FALSE OR i.lifecycle_state = 'CREATE_REQUESTED')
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
        'reconciliation_required', (i.lifecycle_state = 'CREATE_REQUESTED'),
        'cancel_requested', (SELECT j.cancel_requested
                               FROM public.sandbox_broker_jobs AS j
                               WHERE j.job_id = i.job_id),
        'revision', i.revision,
        'attempt_count', i.attempt_count,
        'lease_expires_at', i.lease_expires_at,
        'lease_deadline_at', i.lease_deadline_at
    ) INTO claimed;

    RETURN claimed;
END;
$claim_provisioning_with_reconciliation_flag$;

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
    job_cancel_requested BOOLEAN;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_intent_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$'
       OR COALESCE(p_provisioner_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 1 THEN
        RAISE EXCEPTION 'create-request transition arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT j.state, j.cancel_requested INTO job_state, job_cancel_requested
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' OR job_cancel_requested THEN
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

CREATE OR REPLACE FUNCTION public.sandbox_broker_schedule_provisioning_retry(
    p_job_id TEXT,
    p_provisioner_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_revision BIGINT,
    p_retry_delay_seconds INTEGER,
    p_error_code TEXT,
    p_require_manual_review BOOLEAN DEFAULT FALSE
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $schedule_provisioning_retry$
DECLARE
    job_state TEXT;
    job_cancel_requested BOOLEAN;
    intent_row public.sandbox_broker_provisioning_intents%ROWTYPE;
    retry_at TIMESTAMPTZ;
    manual_review BOOLEAN;
    next_revision BIGINT;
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
       OR p_retry_delay_seconds IS NULL
       OR p_retry_delay_seconds NOT BETWEEN 1 AND 900
       OR COALESCE(p_error_code, '') !~ '^[A-Z][A-Z0-9_]{0,63}$'
       OR p_require_manual_review IS NULL THEN
        RAISE EXCEPTION 'provisioner retry arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    -- All Provisioner state transitions lock the broker job before the intent.
    SELECT j.state, j.cancel_requested INTO job_state, job_cancel_requested
    FROM public.sandbox_broker_jobs AS j
    WHERE j.job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND OR job_state <> 'STARTING' THEN
        RAISE EXCEPTION 'provisioner retry requires a STARTING job'
            USING ERRCODE = '22023';
    END IF;

    SELECT * INTO intent_row
    FROM public.sandbox_broker_provisioning_intents AS i
    WHERE i.job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND
       OR intent_row.lifecycle_state NOT IN ('INTENT_RECORDED', 'CREATE_REQUESTED')
       OR intent_row.lease_owner IS DISTINCT FROM p_provisioner_id
       OR intent_row.lease_token_hash IS DISTINCT FROM p_lease_token_hash
       OR intent_row.revision <> p_expected_revision
       OR intent_row.lease_expires_at IS NULL
       OR intent_row.lease_expires_at <= clock_timestamp()
       OR intent_row.lease_deadline_at IS NULL
       OR intent_row.lease_deadline_at <= clock_timestamp() THEN
        RAISE EXCEPTION 'live matching provisioner lease and revision required'
            USING ERRCODE = '22023';
    END IF;

    manual_review := p_require_manual_review
        OR intent_row.attempt_count >= intent_row.attempt_limit
        OR job_cancel_requested;

    IF manual_review THEN
        retry_at := clock_timestamp();
    ELSE
        retry_at := clock_timestamp()
            + make_interval(secs => p_retry_delay_seconds);
    END IF;

    UPDATE public.sandbox_broker_provisioning_intents AS i
    SET next_attempt_at = retry_at,
        manual_review_required = manual_review,
        last_error_code = p_error_code,
        lease_owner = NULL,
        lease_token_hash = NULL,
        lease_expires_at = NULL,
        lease_deadline_at = NULL,
        revision = i.revision + 1,
        updated_at = clock_timestamp()
    WHERE i.intent_key = intent_row.intent_key
      AND i.job_id = p_job_id
      AND i.revision = p_expected_revision
      AND i.lease_owner = p_provisioner_id
      AND i.lease_token_hash = p_lease_token_hash
      AND i.lease_expires_at > clock_timestamp()
      AND i.lease_deadline_at > clock_timestamp()
    RETURNING i.revision INTO next_revision;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'provisioner lease expired while scheduling retry'
            USING ERRCODE = '22023';
    END IF;

    RETURN jsonb_build_object(
        'job_id', p_job_id,
        'intent_key', intent_row.intent_key,
        'revision', next_revision,
        'next_attempt_at', retry_at,
        'manual_review_required', manual_review,
        'lifecycle_state', intent_row.lifecycle_state,
        'last_error_code', p_error_code
    );
END;
$schedule_provisioning_retry$;
