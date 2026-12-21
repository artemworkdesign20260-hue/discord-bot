-- Fenced, durable retry scheduling for Provisioner attempts.
-- Apply after 20261221a_sandbox_broker_provisioner_lease.sql.
-- This records retry intent only; it never calls a provider or creates a resource.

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
    SELECT j.state INTO job_state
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
        OR intent_row.attempt_count >= intent_row.attempt_limit;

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

GRANT CREATE ON SCHEMA public TO sandbox_broker_provisioner_owner;
ALTER FUNCTION public.sandbox_broker_schedule_provisioning_retry(
    TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, BOOLEAN
) OWNER TO sandbox_broker_provisioner_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_provisioner_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_schedule_provisioning_retry(
    TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, BOOLEAN
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor;

GRANT EXECUTE ON FUNCTION public.sandbox_broker_schedule_provisioning_retry(
    TEXT, TEXT, TEXT, BIGINT, INTEGER, TEXT, BOOLEAN
) TO sandbox_broker_provisioner;
