-- Narrow worker procedures for broker claiming and lease heartbeats.
-- Apply after 20261220_sandbox_broker_jobs.sql.
-- Worker group roles receive EXECUTE only; all table writes run as the
-- non-login SECURITY DEFINER owner under a fixed search_path.

GRANT UPDATE ON sandbox_broker_jobs TO sandbox_broker_api_owner;
GRANT UPDATE ON sandbox_broker_tenant_scheduler TO sandbox_broker_api_owner;

CREATE OR REPLACE FUNCTION sandbox_broker_claim_next(
    p_worker_id TEXT,
    p_lease_token_hash TEXT,
    p_lease_seconds INTEGER DEFAULT 60
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $worker_claim$
DECLARE
    selected_job RECORD;
    next_attempt INTEGER;
    lease_expiry TIMESTAMPTZ;
    hard_deadline TIMESTAMPTZ;
BEGIN
    IF COALESCE(p_worker_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_lease_seconds IS NULL
       OR p_lease_seconds NOT BETWEEN 10 AND 900 THEN
        RAISE EXCEPTION 'worker claim arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    -- Serialize only the short claim transaction so tenant rotation observes
    -- the most recent service timestamp; job execution remains parallel.
    PERFORM pg_advisory_xact_lock(
        hashtextextended('sandbox-broker-global-dispatch', 0)
    );

    SELECT j.job_id, j.tenant_id, j.record, j.cancel_requested,
           j.attempt_count
    INTO selected_job
    FROM public.sandbox_broker_tenant_scheduler AS s
    JOIN public.sandbox_broker_jobs AS j ON j.tenant_id = s.tenant_id
    WHERE j.state = ANY(ARRAY[
        'QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING'
    ]::TEXT[])
      AND j.attempt_count < 3
      AND (j.lease_expires_at IS NULL OR j.lease_expires_at <= now())
    ORDER BY s.last_claimed_at ASC NULLS FIRST,
             s.tenant_id, j.created_at, j.job_id
    FOR UPDATE OF j SKIP LOCKED
    LIMIT 1;

    IF NOT FOUND THEN
        RETURN NULL;
    END IF;

    next_attempt := selected_job.attempt_count + 1;
    -- Hard ceilings are database policy, not caller-controlled arguments.
    hard_deadline := now() + interval '3600 seconds';
    lease_expiry := LEAST(
        now() + (p_lease_seconds * interval '1 second'),
        hard_deadline
    );

    UPDATE public.sandbox_broker_tenant_scheduler
    SET last_claimed_at = clock_timestamp(),
        total_claims = total_claims + 1
    WHERE tenant_id = selected_job.tenant_id;

    UPDATE public.sandbox_broker_jobs
    SET lease_owner = p_worker_id,
        lease_token_hash = p_lease_token_hash,
        lease_deadline_at = hard_deadline,
        lease_expires_at = lease_expiry,
        heartbeat_at = now(),
        attempt_count = next_attempt,
        updated_at = now()
    WHERE tenant_id = selected_job.tenant_id
      AND job_id = selected_job.job_id;

    RETURN jsonb_build_object(
        'record', selected_job.record,
        'cancel_requested', selected_job.cancel_requested,
        'attempt_count', next_attempt,
        'lease_expires_at', lease_expiry,
        'lease_deadline_at', hard_deadline
    );
END;
$worker_claim$;

CREATE OR REPLACE FUNCTION sandbox_broker_heartbeat(
    p_job_id TEXT,
    p_worker_id TEXT,
    p_lease_token_hash TEXT,
    p_lease_seconds INTEGER DEFAULT 60
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $worker_heartbeat$
DECLARE
    heartbeat_result RECORD;
BEGIN
    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_worker_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_lease_seconds IS NULL
       OR p_lease_seconds NOT BETWEEN 10 AND 900 THEN
        RAISE EXCEPTION 'worker heartbeat arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    UPDATE public.sandbox_broker_jobs
    SET lease_expires_at = LEAST(
            now() + (p_lease_seconds * interval '1 second'),
            lease_deadline_at
        ),
        heartbeat_at = now(),
        updated_at = now()
    WHERE job_id = p_job_id
      AND lease_owner = p_worker_id
      AND lease_token_hash = p_lease_token_hash
      AND state = ANY(ARRAY[
          'QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING'
      ]::TEXT[])
      AND lease_expires_at > now()
      AND lease_deadline_at > now()
    RETURNING lease_expires_at, lease_deadline_at, cancel_requested,
              cancellation_deadline_at
    INTO heartbeat_result;

    IF NOT FOUND THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'lease_expires_at', heartbeat_result.lease_expires_at,
        'lease_deadline_at', heartbeat_result.lease_deadline_at,
        'cancel_requested', heartbeat_result.cancel_requested,
        'cancellation_deadline_at', heartbeat_result.cancellation_deadline_at
    );
END;
$worker_heartbeat$;

-- Transfer ownership only after the complete function definitions exist.
GRANT CREATE ON SCHEMA public TO sandbox_broker_api_owner;
ALTER FUNCTION sandbox_broker_claim_next(TEXT, TEXT, INTEGER)
    OWNER TO sandbox_broker_api_owner;
ALTER FUNCTION sandbox_broker_heartbeat(TEXT, TEXT, TEXT, INTEGER)
    OWNER TO sandbox_broker_api_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_api_owner;

REVOKE ALL ON FUNCTION sandbox_broker_claim_next(TEXT, TEXT, INTEGER)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_supervisor;
REVOKE ALL ON FUNCTION sandbox_broker_heartbeat(TEXT, TEXT, TEXT, INTEGER)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_supervisor;

GRANT EXECUTE ON FUNCTION sandbox_broker_claim_next(TEXT, TEXT, INTEGER)
    TO sandbox_broker_worker;
GRANT EXECUTE ON FUNCTION sandbox_broker_heartbeat(TEXT, TEXT, TEXT, INTEGER)
    TO sandbox_broker_worker;
