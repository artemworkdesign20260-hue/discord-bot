-- Lease-fenced worker progress and cleanup handoff.
-- Apply after 20261220a_sandbox_broker_worker_procedures.sql.
-- This intentionally does not finalize terminal outcomes.

CREATE OR REPLACE FUNCTION sandbox_broker_worker_transition(
    p_job_id TEXT,
    p_worker_id TEXT,
    p_lease_token_hash TEXT,
    p_expected_revision BIGINT,
    p_next_state TEXT,
    p_outcome_candidate TEXT DEFAULT NULL
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $worker_transition$
DECLARE
    current_job RECORD;
    next_revision BIGINT;
    next_record JSONB;
BEGIN
    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_worker_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_lease_token_hash, '') !~ '^[0-9a-f]{64}$'
       OR p_expected_revision IS NULL OR p_expected_revision < 0
       OR p_next_state IS NULL
       OR p_next_state NOT IN (
           'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING', 'CLEANUP_PENDING'
       ) THEN
        RAISE EXCEPTION 'worker transition arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    IF p_next_state = 'CLEANUP_PENDING' THEN
        IF p_outcome_candidate IS NULL OR p_outcome_candidate NOT IN (
            'FAIL', 'CANNOT_VERIFY', 'INFRA_ERROR', 'TIMEOUT', 'CANCELLED'
        ) THEN
            RAISE EXCEPTION 'cleanup handoff requires a non-PASS outcome candidate'
                USING ERRCODE = '22023';
        END IF;
    ELSIF p_outcome_candidate IS NOT NULL THEN
        RAISE EXCEPTION 'outcome candidate is only valid for cleanup handoff'
            USING ERRCODE = '22023';
    END IF;

    SELECT job_id, tenant_id, state, revision, record, cancel_requested,
           lease_owner, lease_token_hash, lease_expires_at, lease_deadline_at
    INTO current_job
    FROM public.sandbox_broker_jobs
    WHERE job_id = p_job_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN NULL;
    END IF;

    IF current_job.lease_owner IS DISTINCT FROM p_worker_id
       OR current_job.lease_token_hash IS DISTINCT FROM p_lease_token_hash
       OR current_job.lease_expires_at IS NULL
       OR current_job.lease_expires_at <= clock_timestamp()
       OR current_job.lease_deadline_at IS NULL
       OR current_job.lease_deadline_at <= clock_timestamp() THEN
        RETURN NULL;
    END IF;

    IF current_job.revision <> p_expected_revision THEN
        RAISE EXCEPTION 'broker job revision is stale'
            USING ERRCODE = '40001';
    END IF;

    IF NOT (
        (current_job.state = 'QUEUED' AND p_next_state IN ('VALIDATING', 'CLEANUP_PENDING'))
        OR (current_job.state = 'VALIDATING' AND p_next_state IN ('STARTING', 'CLEANUP_PENDING'))
        OR (current_job.state = 'STARTING' AND p_next_state IN ('RUNNING', 'CLEANUP_PENDING'))
        OR (current_job.state = 'RUNNING' AND p_next_state IN ('COLLECTING', 'CLEANUP_PENDING'))
        OR (current_job.state = 'COLLECTING' AND p_next_state = 'CLEANUP_PENDING')
    ) THEN
        RAISE EXCEPTION 'broker state transition is not permitted'
            USING ERRCODE = '22023';
    END IF;

    IF current_job.cancel_requested
       AND NOT (
           p_next_state = 'CLEANUP_PENDING'
           AND p_outcome_candidate = 'CANCELLED'
       ) THEN
        RAISE EXCEPTION 'cancellation must be acknowledged through cleanup handoff'
            USING ERRCODE = '55000';
    END IF;

    next_revision := p_expected_revision + 1;
    next_record := jsonb_set(
        jsonb_set(current_job.record, '{state}', to_jsonb(p_next_state), TRUE),
        '{revision}', to_jsonb(next_revision), TRUE
    );

    UPDATE public.sandbox_broker_jobs
    SET state = p_next_state,
        revision = next_revision,
        record = next_record,
        outcome_candidate = CASE
            WHEN p_next_state = 'CLEANUP_PENDING' THEN p_outcome_candidate
            ELSE outcome_candidate
        END,
        lease_owner = CASE WHEN p_next_state = 'CLEANUP_PENDING' THEN NULL ELSE lease_owner END,
        lease_token_hash = CASE WHEN p_next_state = 'CLEANUP_PENDING' THEN NULL ELSE lease_token_hash END,
        lease_expires_at = CASE WHEN p_next_state = 'CLEANUP_PENDING' THEN NULL ELSE lease_expires_at END,
        lease_deadline_at = CASE WHEN p_next_state = 'CLEANUP_PENDING' THEN NULL ELSE lease_deadline_at END,
        updated_at = clock_timestamp()
    WHERE job_id = p_job_id
      AND revision = p_expected_revision;

    RETURN next_record;
END;
$worker_transition$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_api_owner;
ALTER FUNCTION sandbox_broker_worker_transition(
    TEXT, TEXT, TEXT, BIGINT, TEXT, TEXT
) OWNER TO sandbox_broker_api_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_api_owner;

REVOKE ALL ON FUNCTION sandbox_broker_worker_transition(
    TEXT, TEXT, TEXT, BIGINT, TEXT, TEXT
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_supervisor;

GRANT EXECUTE ON FUNCTION sandbox_broker_worker_transition(
    TEXT, TEXT, TEXT, BIGINT, TEXT, TEXT
) TO sandbox_broker_worker;
