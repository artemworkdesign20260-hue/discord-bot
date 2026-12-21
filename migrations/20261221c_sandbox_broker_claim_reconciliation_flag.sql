-- Make the reconcile-before-retry requirement explicit in every Provisioner claim.
-- Apply after 20261221b_sandbox_broker_provisioner_retry.sql.
-- This does not assert provider state; it tells the caller which workflow is required.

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
        'revision', i.revision,
        'attempt_count', i.attempt_count,
        'lease_expires_at', i.lease_expires_at,
        'lease_deadline_at', i.lease_deadline_at
    ) INTO claimed;

    RETURN claimed;
END;
$claim_provisioning_with_reconciliation_flag$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_provisioner_owner;
ALTER FUNCTION public.sandbox_broker_claim_provisioning_intent(TEXT, TEXT, INTEGER)
    OWNER TO sandbox_broker_provisioner_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_provisioner_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_claim_provisioning_intent(TEXT, TEXT, INTEGER)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_claim_provisioning_intent(TEXT, TEXT, INTEGER)
    TO sandbox_broker_provisioner;
