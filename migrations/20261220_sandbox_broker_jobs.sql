-- Apply explicitly to the dedicated broker database only.
-- This migration is not invoked by Grox startup or CI.
CREATE TABLE IF NOT EXISTS sandbox_broker_jobs (
    job_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_nonce TEXT NOT NULL,
    request_fingerprint CHAR(64) NOT NULL
        CHECK (request_fingerprint ~ '^[0-9a-f]{64}$'),
    state TEXT NOT NULL CHECK (state IN (
        'QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING',
        'CLEANUP_PENDING',
        'PASS', 'FAIL', 'CANNOT_VERIFY', 'INFRA_ERROR', 'TIMEOUT', 'CANCELLED'
    )),
    outcome_candidate TEXT CHECK (outcome_candidate IS NULL OR outcome_candidate IN (
        'PASS', 'FAIL', 'CANNOT_VERIFY', 'INFRA_ERROR', 'TIMEOUT', 'CANCELLED'
    )),
    revision BIGINT NOT NULL CHECK (revision >= 0),
    record JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    lease_owner TEXT,
    lease_token_hash CHAR(64),
    lease_expires_at TIMESTAMPTZ,
    lease_deadline_at TIMESTAMPTZ,
    heartbeat_at TIMESTAMPTZ,
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    cancel_requested BOOLEAN NOT NULL DEFAULT FALSE,
    cancel_requested_at TIMESTAMPTZ,
    cancellation_deadline_at TIMESTAMPTZ,

    CONSTRAINT sandbox_broker_jobs_tenant_idempotency_key
        UNIQUE (tenant_id, idempotency_key),
    CONSTRAINT sandbox_broker_jobs_tenant_nonce_key
        UNIQUE (tenant_id, request_nonce),
    CONSTRAINT sandbox_broker_jobs_record_matches_columns CHECK (
        jsonb_typeof(record) = 'object'
        AND record ?& ARRAY[
            'job_id', 'tenant_id', 'idempotency_key', 'request_nonce',
            'request_fingerprint', 'state', 'revision'
        ]
        AND record->>'job_id' = job_id
        AND record->>'tenant_id' = tenant_id
        AND record->>'idempotency_key' = idempotency_key
        AND record->>'request_nonce' = request_nonce
        AND record->>'request_fingerprint' = request_fingerprint
        AND record->>'state' = state
        AND (record->>'revision')::BIGINT = revision
    ),
    CONSTRAINT sandbox_broker_jobs_lease_shape_check CHECK (
        (lease_owner IS NULL AND lease_token_hash IS NULL
         AND lease_expires_at IS NULL AND lease_deadline_at IS NULL)
        OR
        (lease_owner IS NOT NULL AND lease_token_hash IS NOT NULL
         AND lease_token_hash ~ '^[0-9a-f]{64}$'
         AND lease_expires_at IS NOT NULL AND lease_deadline_at IS NOT NULL
         AND lease_deadline_at >= lease_expires_at)
    ),
    CONSTRAINT sandbox_broker_jobs_cancel_deadline_shape_check CHECK (
        (cancel_requested = FALSE AND cancel_requested_at IS NULL
         AND cancellation_deadline_at IS NULL)
        OR
        (cancel_requested = TRUE AND cancel_requested_at IS NOT NULL
         AND cancellation_deadline_at IS NOT NULL
         AND cancellation_deadline_at >= cancel_requested_at)
    )
);

-- Add fields safely when upgrading a database created from an earlier draft.
ALTER TABLE sandbox_broker_jobs
    ADD COLUMN IF NOT EXISTS lease_owner TEXT,
    ADD COLUMN IF NOT EXISTS lease_token_hash CHAR(64),
    ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS lease_deadline_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS attempt_count INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS cancel_requested BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS cancel_requested_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS cancellation_deadline_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS outcome_candidate TEXT;

-- Upgrade an earlier draft without treating any worker assertion as cleanup proof.
ALTER TABLE sandbox_broker_jobs
    DROP CONSTRAINT IF EXISTS sandbox_broker_jobs_state_check;
ALTER TABLE sandbox_broker_jobs
    ADD CONSTRAINT sandbox_broker_jobs_state_check CHECK (state IN (
        'QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING',
        'CLEANUP_PENDING',
        'PASS', 'FAIL', 'CANNOT_VERIFY', 'INFRA_ERROR', 'TIMEOUT', 'CANCELLED'
    ));
ALTER TABLE sandbox_broker_jobs
    DROP CONSTRAINT IF EXISTS sandbox_broker_jobs_outcome_candidate_check;
ALTER TABLE sandbox_broker_jobs
    ADD CONSTRAINT sandbox_broker_jobs_outcome_candidate_check CHECK (
        outcome_candidate IS NULL OR (
            outcome_candidate IN (
                'PASS', 'FAIL', 'CANNOT_VERIFY', 'INFRA_ERROR', 'TIMEOUT', 'CANCELLED'
            )
            AND state = 'CLEANUP_PENDING'
        )
    );
ALTER TABLE sandbox_broker_jobs
    DROP CONSTRAINT IF EXISTS sandbox_broker_jobs_cleanup_pending_candidate_check;
ALTER TABLE sandbox_broker_jobs
    ADD CONSTRAINT sandbox_broker_jobs_cleanup_pending_candidate_check CHECK (
        state <> 'CLEANUP_PENDING' OR outcome_candidate IS NOT NULL
    );
ALTER TABLE sandbox_broker_jobs
    DROP CONSTRAINT IF EXISTS sandbox_broker_jobs_cleanup_pending_shape_check;
ALTER TABLE sandbox_broker_jobs
    ADD CONSTRAINT sandbox_broker_jobs_cleanup_pending_shape_check CHECK (
        state <> 'CLEANUP_PENDING' OR (
            outcome_candidate IS NOT NULL
            AND lease_owner IS NULL
            AND lease_token_hash IS NULL
            AND lease_expires_at IS NULL
            AND lease_deadline_at IS NULL
        )
    );

-- Never extend an existing lease while upgrading the schema.
UPDATE sandbox_broker_jobs
SET lease_deadline_at = lease_expires_at
WHERE lease_owner IS NOT NULL AND lease_deadline_at IS NULL;

-- Preserve existing cancellation flags with a bounded grace period.
UPDATE sandbox_broker_jobs
SET cancel_requested_at = COALESCE(cancel_requested_at, updated_at, now()),
    cancellation_deadline_at = COALESCE(
        cancellation_deadline_at,
        COALESCE(cancel_requested_at, updated_at, now()) + interval '120 seconds'
    )
WHERE cancel_requested = TRUE;

ALTER TABLE sandbox_broker_jobs
    DROP CONSTRAINT IF EXISTS sandbox_broker_jobs_attempt_count_check;
ALTER TABLE sandbox_broker_jobs
    ADD CONSTRAINT sandbox_broker_jobs_attempt_count_check
    CHECK (attempt_count >= 0);

ALTER TABLE sandbox_broker_jobs
    DROP CONSTRAINT IF EXISTS sandbox_broker_jobs_lease_shape_check;
ALTER TABLE sandbox_broker_jobs
    ADD CONSTRAINT sandbox_broker_jobs_lease_shape_check CHECK (
        (lease_owner IS NULL AND lease_token_hash IS NULL
         AND lease_expires_at IS NULL AND lease_deadline_at IS NULL)
        OR
        (lease_owner IS NOT NULL AND lease_token_hash IS NOT NULL
         AND lease_token_hash ~ '^[0-9a-f]{64}$'
         AND lease_expires_at IS NOT NULL AND lease_deadline_at IS NOT NULL
         AND lease_deadline_at >= lease_expires_at)
    );

ALTER TABLE sandbox_broker_jobs
    DROP CONSTRAINT IF EXISTS sandbox_broker_jobs_cancel_deadline_shape_check;
ALTER TABLE sandbox_broker_jobs
    ADD CONSTRAINT sandbox_broker_jobs_cancel_deadline_shape_check CHECK (
        (cancel_requested = FALSE AND cancel_requested_at IS NULL
         AND cancellation_deadline_at IS NULL)
        OR
        (cancel_requested = TRUE AND cancel_requested_at IS NOT NULL
         AND cancellation_deadline_at IS NOT NULL
         AND cancellation_deadline_at >= cancel_requested_at)
    );

-- Dedicated database roles are trust boundaries; grant login/service roles
-- membership only through the database administration process.
DO $roles$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sandbox_broker_worker') THEN
        CREATE ROLE sandbox_broker_worker NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sandbox_broker_supervisor') THEN
        CREATE ROLE sandbox_broker_supervisor NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sandbox_broker_api_owner') THEN
        CREATE ROLE sandbox_broker_api_owner NOLOGIN;
    END IF;
END;
$roles$;
-- Normalize even pre-existing roles: none may be a login or privileged role.
ALTER ROLE sandbox_broker_worker
    NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
ALTER ROLE sandbox_broker_supervisor
    NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
ALTER ROLE sandbox_broker_api_owner
    NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
-- Fail closed: worker/supervisor group roles have no direct table access.
-- Only the narrow session_user-bound read procedure is currently exposed;
-- do not grant application logins membership until the full API exists.
REVOKE ALL PRIVILEGES ON sandbox_broker_jobs
    FROM sandbox_broker_worker, sandbox_broker_supervisor;
 
-- Trusted database-principal mapping. Only a database administrator may
-- provision mappings; application roles cannot self-assign a tenant.
CREATE TABLE IF NOT EXISTS sandbox_broker_tenant_principals (
    database_role NAME PRIMARY KEY,
    tenant_id TEXT NOT NULL CHECK (length(tenant_id) BETWEEN 1 AND 128)
);
REVOKE ALL PRIVILEGES ON sandbox_broker_tenant_principals
    FROM PUBLIC, sandbox_broker_worker, sandbox_broker_supervisor;
GRANT USAGE ON SCHEMA public TO sandbox_broker_api_owner;
GRANT SELECT, INSERT ON sandbox_broker_jobs
    TO sandbox_broker_api_owner;
GRANT SELECT ON sandbox_broker_tenant_principals
    TO sandbox_broker_api_owner;

-- Minimal tenant-scoped read API. session_user is the authenticated login
-- principal; unlike a caller-provided tenant_id or custom GUC, an ordinary
-- login cannot change it. This function intentionally accepts no tenant ID.
CREATE OR REPLACE FUNCTION sandbox_broker_get_own_job(p_job_id TEXT)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $tenant_read$
DECLARE
    bound_tenant TEXT;
    job_record JSONB;
BEGIN
    SELECT tenant_id INTO bound_tenant
    FROM public.sandbox_broker_tenant_principals
    WHERE database_role = session_user;

    IF bound_tenant IS NULL THEN
        RAISE EXCEPTION 'database principal is not bound to a broker tenant'
            USING ERRCODE = '42501';
    END IF;

    SELECT record INTO job_record
    FROM public.sandbox_broker_jobs
    WHERE tenant_id = bound_tenant AND job_id = p_job_id;

    RETURN job_record;
END;
$tenant_read$;
-- PostgreSQL requires the new function owner to have CREATE on the
-- containing schema during ownership transfer; remove that privilege at once.
GRANT CREATE ON SCHEMA public TO sandbox_broker_api_owner;
ALTER FUNCTION sandbox_broker_get_own_job(TEXT) OWNER TO sandbox_broker_api_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_api_owner;
GRANT USAGE ON SCHEMA public TO sandbox_broker_worker;
REVOKE ALL ON FUNCTION sandbox_broker_get_own_job(TEXT)
    FROM PUBLIC, sandbox_broker_worker, sandbox_broker_supervisor;
GRANT EXECUTE ON FUNCTION sandbox_broker_get_own_job(TEXT)
    TO sandbox_broker_worker;

-- Tenant-scoped admission API. The caller supplies a prevalidated, signed
-- request record, but tenant authority always comes from session_user.

CREATE OR REPLACE FUNCTION sandbox_broker_accept_own_job(p_record JSONB)
RETURNS TABLE(job_record JSONB, created BOOLEAN)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $tenant_accept$
DECLARE
    bound_tenant TEXT;
    existing_record JSONB;
    supplied_fingerprint TEXT;
    supplied_job_id TEXT;
    supplied_idempotency_key TEXT;
    supplied_nonce TEXT;
    global_active_count BIGINT;
    tenant_active_count BIGINT;
BEGIN
    SELECT tenant_id INTO bound_tenant
    FROM public.sandbox_broker_tenant_principals
    WHERE database_role = session_user;

    IF bound_tenant IS NULL THEN
        RAISE EXCEPTION 'database principal is not bound to a broker tenant'
            USING ERRCODE = '42501';
    END IF;

    IF p_record IS NULL OR jsonb_typeof(p_record) <> 'object' THEN
        RAISE EXCEPTION 'broker job record must be a JSON object'
            USING ERRCODE = '22023';
    END IF;

    IF (SELECT count(*) FROM jsonb_object_keys(p_record)) <> 17
       OR NOT (p_record ?& ARRAY[
           'schema_version', 'job_id', 'tenant_id', 'idempotency_key',
           'request_nonce', 'issued_at', 'expires_at', 'project_digest',
           'criteria_digest', 'harness_version', 'harness_digest',
           'dsl_version', 'resource_profile_version', 'bundle_size_bytes',
           'request_fingerprint', 'state', 'revision'
       ]) THEN
        RAISE EXCEPTION 'broker job record fields are invalid'
            USING ERRCODE = '22023';
    END IF;

    IF p_record->>'tenant_id' IS DISTINCT FROM bound_tenant THEN
        RAISE EXCEPTION 'broker tenant does not match authenticated database principal'
            USING ERRCODE = '42501';
    END IF;

    supplied_job_id := p_record->>'job_id';
    supplied_idempotency_key := p_record->>'idempotency_key';
    supplied_nonce := p_record->>'request_nonce';
    supplied_fingerprint := p_record->>'request_fingerprint';

    IF jsonb_typeof(p_record->'schema_version') IS DISTINCT FROM 'number'
       OR jsonb_typeof(p_record->'bundle_size_bytes') IS DISTINCT FROM 'number'
       OR jsonb_typeof(p_record->'revision') IS DISTINCT FROM 'number'
       OR jsonb_typeof(p_record->'job_id') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p_record->'tenant_id') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p_record->'idempotency_key') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p_record->'request_nonce') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p_record->'issued_at') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p_record->'expires_at') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p_record->'project_digest') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p_record->'criteria_digest') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p_record->'harness_version') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p_record->'harness_digest') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p_record->'dsl_version') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p_record->'resource_profile_version') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p_record->'request_fingerprint') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p_record->'state') IS DISTINCT FROM 'string'
       OR p_record->>'schema_version' IS DISTINCT FROM '1'
       OR p_record->>'state' IS DISTINCT FROM 'QUEUED'
       OR p_record->>'revision' IS DISTINCT FROM '0'
       OR COALESCE(supplied_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(supplied_idempotency_key, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(supplied_nonce, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(supplied_fingerprint, '') !~ '^[0-9a-f]{64}$'
       OR COALESCE(p_record->>'project_digest', '') !~ '^[0-9a-f]{64}$'
       OR COALESCE(p_record->>'criteria_digest', '') !~ '^[0-9a-f]{64}$'
       OR COALESCE(p_record->>'harness_digest', '') !~ '^[0-9a-f]{64}$'
       OR p_record->>'dsl_version' IS DISTINCT FROM '1'
       OR p_record->>'resource_profile_version' IS DISTINCT FROM 'discord-small-v1'
       OR COALESCE(p_record->>'bundle_size_bytes', '') !~ '^[0-9]+$'
       OR (p_record->>'bundle_size_bytes')::BIGINT NOT BETWEEN 1 AND 20971520
       OR COALESCE(p_record->>'harness_version', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'
       OR COALESCE(p_record->>'issued_at', '') !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]{1,6})?Z$'
       OR COALESCE(p_record->>'expires_at', '') !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]{1,6})?Z$' THEN
        RAISE EXCEPTION 'broker job record violates admission policy'
            USING ERRCODE = '22023';
    END IF;

    PERFORM pg_advisory_xact_lock(
        hashtextextended('sandbox-broker-global-admission', 0)
    );
    PERFORM pg_advisory_xact_lock(hashtextextended(bound_tenant, 0));

    SELECT j.record INTO existing_record
    FROM public.sandbox_broker_jobs AS j
    WHERE j.tenant_id = bound_tenant
      AND j.idempotency_key = supplied_idempotency_key;

    IF existing_record IS NOT NULL THEN
        IF existing_record->>'request_fingerprint' <> supplied_fingerprint THEN
            RAISE EXCEPTION 'idempotency key belongs to a different request'
                USING ERRCODE = '23505';
        END IF;
        RETURN QUERY SELECT existing_record, FALSE;
        RETURN;
    END IF;

    SELECT count(*) INTO global_active_count
    FROM public.sandbox_broker_jobs
    WHERE state IN (
        'QUEUED', 'VALIDATING', 'STARTING', 'RUNNING',
        'COLLECTING', 'CLEANUP_PENDING'
    );
    IF global_active_count >= 1000 THEN
        RAISE EXCEPTION 'broker global active-job quota exceeded'
            USING ERRCODE = '54000';
    END IF;

    SELECT count(*) INTO tenant_active_count
    FROM public.sandbox_broker_jobs
    WHERE tenant_id = bound_tenant
      AND state IN (
          'QUEUED', 'VALIDATING', 'STARTING', 'RUNNING',
          'COLLECTING', 'CLEANUP_PENDING'
      );
    IF tenant_active_count >= 3 THEN
        RAISE EXCEPTION 'tenant active-job quota exceeded'
            USING ERRCODE = '54000';
    END IF;

    INSERT INTO public.sandbox_broker_jobs (
        job_id, tenant_id, idempotency_key, request_nonce,
        request_fingerprint, state, revision, record
    ) VALUES (
        supplied_job_id, bound_tenant, supplied_idempotency_key, supplied_nonce,
        supplied_fingerprint, 'QUEUED', 0, p_record
    );

    INSERT INTO public.sandbox_broker_tenant_scheduler (tenant_id)
    VALUES (bound_tenant)
    ON CONFLICT (tenant_id) DO NOTHING;

    RETURN QUERY SELECT p_record, TRUE;
END;
$tenant_accept$;
GRANT CREATE ON SCHEMA public TO sandbox_broker_api_owner;
ALTER FUNCTION sandbox_broker_accept_own_job(JSONB) OWNER TO sandbox_broker_api_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_api_owner;
REVOKE ALL ON FUNCTION sandbox_broker_accept_own_job(JSONB)
    FROM PUBLIC, sandbox_broker_worker, sandbox_broker_supervisor;
GRANT EXECUTE ON FUNCTION sandbox_broker_accept_own_job(JSONB)
    TO sandbox_broker_worker;

CREATE OR REPLACE FUNCTION sandbox_broker_guard_cleanup_finalization()
RETURNS trigger
LANGUAGE plpgsql
AS $guard$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.state <> 'QUEUED' THEN
            RAISE EXCEPTION 'new broker jobs must start in QUEUED';
        END IF;
        RETURN NEW;
    END IF;

    IF current_user <> 'sandbox_broker_supervisor' AND (
        NEW.job_id IS DISTINCT FROM OLD.job_id
        OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
        OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
        OR NEW.request_nonce IS DISTINCT FROM OLD.request_nonce
        OR NEW.request_fingerprint IS DISTINCT FROM OLD.request_fingerprint
        OR (NEW.record - ARRAY['state', 'revision'])
           IS DISTINCT FROM (OLD.record - ARRAY['state', 'revision'])
    ) THEN
        RAISE EXCEPTION 'worker cannot alter immutable broker request identity';
    END IF;

    IF OLD.state IN ('PASS', 'FAIL', 'CANNOT_VERIFY', 'INFRA_ERROR', 'TIMEOUT', 'CANCELLED')
       AND NEW.state IS DISTINCT FROM OLD.state
       AND current_user <> 'sandbox_broker_supervisor' THEN
        RAISE EXCEPTION 'terminal broker states are immutable';
    END IF;

    IF OLD.state = 'CLEANUP_PENDING'
       AND current_user <> 'sandbox_broker_supervisor' THEN
        IF NEW.state <> OLD.state
           OR NEW.outcome_candidate IS DISTINCT FROM OLD.outcome_candidate THEN
            RAISE EXCEPTION 'only cleanup supervisor may finalize or alter pending cleanup';
        END IF;
    END IF;

    IF NEW.state IS DISTINCT FROM OLD.state
       AND current_user <> 'sandbox_broker_supervisor' THEN
        IF NOT (
            (OLD.state = 'QUEUED' AND NEW.state IN ('VALIDATING', 'CANCELLED'))
            OR (OLD.state = 'VALIDATING' AND NEW.state IN ('STARTING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'STARTING' AND NEW.state IN ('RUNNING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'RUNNING' AND NEW.state IN ('COLLECTING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'COLLECTING' AND NEW.state = 'CLEANUP_PENDING')
        ) THEN
            RAISE EXCEPTION 'broker state transition is not permitted for this role';
        END IF;
        IF OLD.state = 'QUEUED' AND NEW.state = 'CANCELLED' THEN
            IF OLD.lease_owner IS NOT NULL OR NEW.lease_owner IS NOT NULL THEN
                RAISE EXCEPTION 'only an unclaimed queued job may be cancelled directly';
            END IF;
        ELSE
            IF OLD.lease_owner IS NULL
               OR OLD.lease_expires_at <= now()
               OR OLD.lease_deadline_at <= now() THEN
                RAISE EXCEPTION 'worker state transition requires a live prior lease';
            END IF;
            IF NEW.state = 'CLEANUP_PENDING' THEN
                IF NEW.lease_owner IS NOT NULL OR NEW.lease_token_hash IS NOT NULL
                   OR NEW.lease_expires_at IS NOT NULL OR NEW.lease_deadline_at IS NOT NULL THEN
                    RAISE EXCEPTION 'cleanup handoff must release the execution lease';
                END IF;
            ELSIF NEW.lease_owner IS DISTINCT FROM OLD.lease_owner
               OR NEW.lease_token_hash IS DISTINCT FROM OLD.lease_token_hash THEN
                RAISE EXCEPTION 'worker transition cannot replace its own lease';
            END IF;
        END IF;
    END IF;

    RETURN NEW;
END;
$guard$;

DROP TRIGGER IF EXISTS sandbox_broker_cleanup_finalization_guard
    ON sandbox_broker_jobs;
CREATE TRIGGER sandbox_broker_cleanup_finalization_guard
    BEFORE INSERT OR UPDATE ON sandbox_broker_jobs
    FOR EACH ROW EXECUTE FUNCTION sandbox_broker_guard_cleanup_finalization();

CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_tenant_state_created_idx
    ON sandbox_broker_jobs (tenant_id, state, created_at);
DROP INDEX IF EXISTS sandbox_broker_jobs_claim_idx;
CREATE INDEX sandbox_broker_jobs_claim_idx
    ON sandbox_broker_jobs (state, created_at, job_id)
    WHERE state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');
DROP INDEX IF EXISTS sandbox_broker_jobs_global_state_idx;
CREATE INDEX sandbox_broker_jobs_global_state_idx
    ON sandbox_broker_jobs (state, created_at)
    WHERE state IN (
        'QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING', 'CLEANUP_PENDING'
    );
CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_cancel_overdue_idx
    ON sandbox_broker_jobs (tenant_id, cancellation_deadline_at, job_id)
    WHERE cancel_requested = TRUE
      AND state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');
CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_cleanup_pending_idx
    ON sandbox_broker_jobs (tenant_id, updated_at, job_id)
    WHERE state = 'CLEANUP_PENDING';

-- Fair tenant dispatch state: least-recently-served tenant is selected first.
CREATE TABLE IF NOT EXISTS sandbox_broker_tenant_scheduler (
    tenant_id TEXT PRIMARY KEY,
    last_claimed_at TIMESTAMPTZ,
    total_claims BIGINT NOT NULL DEFAULT 0 CHECK (total_claims >= 0)
);
GRANT INSERT ON sandbox_broker_tenant_scheduler
    TO sandbox_broker_api_owner;
REVOKE ALL PRIVILEGES ON sandbox_broker_tenant_scheduler
    FROM sandbox_broker_worker, sandbox_broker_supervisor;

INSERT INTO sandbox_broker_tenant_scheduler (tenant_id)
SELECT DISTINCT tenant_id FROM sandbox_broker_jobs
ON CONFLICT (tenant_id) DO NOTHING;

       OR supplied_idempotency_key !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}


CREATE OR REPLACE FUNCTION sandbox_broker_guard_cleanup_finalization()
RETURNS trigger
LANGUAGE plpgsql
AS $guard$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.state <> 'QUEUED' THEN
            RAISE EXCEPTION 'new broker jobs must start in QUEUED';
        END IF;
        RETURN NEW;
    END IF;

    IF current_user <> 'sandbox_broker_supervisor' AND (
        NEW.job_id IS DISTINCT FROM OLD.job_id
        OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
        OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
        OR NEW.request_nonce IS DISTINCT FROM OLD.request_nonce
        OR NEW.request_fingerprint IS DISTINCT FROM OLD.request_fingerprint
        OR (NEW.record - ARRAY['state', 'revision'])
           IS DISTINCT FROM (OLD.record - ARRAY['state', 'revision'])
    ) THEN
        RAISE EXCEPTION 'worker cannot alter immutable broker request identity';
    END IF;

    IF OLD.state IN ('PASS', 'FAIL', 'CANNOT_VERIFY', 'INFRA_ERROR', 'TIMEOUT', 'CANCELLED')
       AND NEW.state IS DISTINCT FROM OLD.state
       AND current_user <> 'sandbox_broker_supervisor' THEN
        RAISE EXCEPTION 'terminal broker states are immutable';
    END IF;

    IF OLD.state = 'CLEANUP_PENDING'
       AND current_user <> 'sandbox_broker_supervisor' THEN
        IF NEW.state <> OLD.state
           OR NEW.outcome_candidate IS DISTINCT FROM OLD.outcome_candidate THEN
            RAISE EXCEPTION 'only cleanup supervisor may finalize or alter pending cleanup';
        END IF;
    END IF;

    IF NEW.state IS DISTINCT FROM OLD.state
       AND current_user <> 'sandbox_broker_supervisor' THEN
        IF NOT (
            (OLD.state = 'QUEUED' AND NEW.state IN ('VALIDATING', 'CANCELLED'))
            OR (OLD.state = 'VALIDATING' AND NEW.state IN ('STARTING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'STARTING' AND NEW.state IN ('RUNNING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'RUNNING' AND NEW.state IN ('COLLECTING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'COLLECTING' AND NEW.state = 'CLEANUP_PENDING')
        ) THEN
            RAISE EXCEPTION 'broker state transition is not permitted for this role';
        END IF;
        IF OLD.state = 'QUEUED' AND NEW.state = 'CANCELLED' THEN
            IF OLD.lease_owner IS NOT NULL OR NEW.lease_owner IS NOT NULL THEN
                RAISE EXCEPTION 'only an unclaimed queued job may be cancelled directly';
            END IF;
        ELSE
            IF OLD.lease_owner IS NULL
               OR OLD.lease_expires_at <= now()
               OR OLD.lease_deadline_at <= now() THEN
                RAISE EXCEPTION 'worker state transition requires a live prior lease';
            END IF;
            IF NEW.state = 'CLEANUP_PENDING' THEN
                IF NEW.lease_owner IS NOT NULL OR NEW.lease_token_hash IS NOT NULL
                   OR NEW.lease_expires_at IS NOT NULL OR NEW.lease_deadline_at IS NOT NULL THEN
                    RAISE EXCEPTION 'cleanup handoff must release the execution lease';
                END IF;
            ELSIF NEW.lease_owner IS DISTINCT FROM OLD.lease_owner
               OR NEW.lease_token_hash IS DISTINCT FROM OLD.lease_token_hash THEN
                RAISE EXCEPTION 'worker transition cannot replace its own lease';
            END IF;
        END IF;
    END IF;

    RETURN NEW;
END;
$guard$;

DROP TRIGGER IF EXISTS sandbox_broker_cleanup_finalization_guard
    ON sandbox_broker_jobs;
CREATE TRIGGER sandbox_broker_cleanup_finalization_guard
    BEFORE INSERT OR UPDATE ON sandbox_broker_jobs
    FOR EACH ROW EXECUTE FUNCTION sandbox_broker_guard_cleanup_finalization();

CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_tenant_state_created_idx
    ON sandbox_broker_jobs (tenant_id, state, created_at);
DROP INDEX IF EXISTS sandbox_broker_jobs_claim_idx;
CREATE INDEX sandbox_broker_jobs_claim_idx
    ON sandbox_broker_jobs (state, created_at, job_id)
    WHERE state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');
DROP INDEX IF EXISTS sandbox_broker_jobs_global_state_idx;
CREATE INDEX sandbox_broker_jobs_global_state_idx
    ON sandbox_broker_jobs (state, created_at)
    WHERE state IN (
        'QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING', 'CLEANUP_PENDING'
    );
CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_cancel_overdue_idx
    ON sandbox_broker_jobs (tenant_id, cancellation_deadline_at, job_id)
    WHERE cancel_requested = TRUE
      AND state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');
CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_cleanup_pending_idx
    ON sandbox_broker_jobs (tenant_id, updated_at, job_id)
    WHERE state = 'CLEANUP_PENDING';

-- Fair tenant dispatch state: least-recently-served tenant is selected first.
CREATE TABLE IF NOT EXISTS sandbox_broker_tenant_scheduler (
    tenant_id TEXT PRIMARY KEY,
    last_claimed_at TIMESTAMPTZ,
    total_claims BIGINT NOT NULL DEFAULT 0 CHECK (total_claims >= 0)
);
REVOKE ALL PRIVILEGES ON sandbox_broker_tenant_scheduler
    FROM sandbox_broker_worker, sandbox_broker_supervisor;

INSERT INTO sandbox_broker_tenant_scheduler (tenant_id)
SELECT DISTINCT tenant_id FROM sandbox_broker_jobs
ON CONFLICT (tenant_id) DO NOTHING;

       OR supplied_nonce !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}


CREATE OR REPLACE FUNCTION sandbox_broker_guard_cleanup_finalization()
RETURNS trigger
LANGUAGE plpgsql
AS $guard$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.state <> 'QUEUED' THEN
            RAISE EXCEPTION 'new broker jobs must start in QUEUED';
        END IF;
        RETURN NEW;
    END IF;

    IF current_user <> 'sandbox_broker_supervisor' AND (
        NEW.job_id IS DISTINCT FROM OLD.job_id
        OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
        OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
        OR NEW.request_nonce IS DISTINCT FROM OLD.request_nonce
        OR NEW.request_fingerprint IS DISTINCT FROM OLD.request_fingerprint
        OR (NEW.record - ARRAY['state', 'revision'])
           IS DISTINCT FROM (OLD.record - ARRAY['state', 'revision'])
    ) THEN
        RAISE EXCEPTION 'worker cannot alter immutable broker request identity';
    END IF;

    IF OLD.state IN ('PASS', 'FAIL', 'CANNOT_VERIFY', 'INFRA_ERROR', 'TIMEOUT', 'CANCELLED')
       AND NEW.state IS DISTINCT FROM OLD.state
       AND current_user <> 'sandbox_broker_supervisor' THEN
        RAISE EXCEPTION 'terminal broker states are immutable';
    END IF;

    IF OLD.state = 'CLEANUP_PENDING'
       AND current_user <> 'sandbox_broker_supervisor' THEN
        IF NEW.state <> OLD.state
           OR NEW.outcome_candidate IS DISTINCT FROM OLD.outcome_candidate THEN
            RAISE EXCEPTION 'only cleanup supervisor may finalize or alter pending cleanup';
        END IF;
    END IF;

    IF NEW.state IS DISTINCT FROM OLD.state
       AND current_user <> 'sandbox_broker_supervisor' THEN
        IF NOT (
            (OLD.state = 'QUEUED' AND NEW.state IN ('VALIDATING', 'CANCELLED'))
            OR (OLD.state = 'VALIDATING' AND NEW.state IN ('STARTING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'STARTING' AND NEW.state IN ('RUNNING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'RUNNING' AND NEW.state IN ('COLLECTING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'COLLECTING' AND NEW.state = 'CLEANUP_PENDING')
        ) THEN
            RAISE EXCEPTION 'broker state transition is not permitted for this role';
        END IF;
        IF OLD.state = 'QUEUED' AND NEW.state = 'CANCELLED' THEN
            IF OLD.lease_owner IS NOT NULL OR NEW.lease_owner IS NOT NULL THEN
                RAISE EXCEPTION 'only an unclaimed queued job may be cancelled directly';
            END IF;
        ELSE
            IF OLD.lease_owner IS NULL
               OR OLD.lease_expires_at <= now()
               OR OLD.lease_deadline_at <= now() THEN
                RAISE EXCEPTION 'worker state transition requires a live prior lease';
            END IF;
            IF NEW.state = 'CLEANUP_PENDING' THEN
                IF NEW.lease_owner IS NOT NULL OR NEW.lease_token_hash IS NOT NULL
                   OR NEW.lease_expires_at IS NOT NULL OR NEW.lease_deadline_at IS NOT NULL THEN
                    RAISE EXCEPTION 'cleanup handoff must release the execution lease';
                END IF;
            ELSIF NEW.lease_owner IS DISTINCT FROM OLD.lease_owner
               OR NEW.lease_token_hash IS DISTINCT FROM OLD.lease_token_hash THEN
                RAISE EXCEPTION 'worker transition cannot replace its own lease';
            END IF;
        END IF;
    END IF;

    RETURN NEW;
END;
$guard$;

DROP TRIGGER IF EXISTS sandbox_broker_cleanup_finalization_guard
    ON sandbox_broker_jobs;
CREATE TRIGGER sandbox_broker_cleanup_finalization_guard
    BEFORE INSERT OR UPDATE ON sandbox_broker_jobs
    FOR EACH ROW EXECUTE FUNCTION sandbox_broker_guard_cleanup_finalization();

CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_tenant_state_created_idx
    ON sandbox_broker_jobs (tenant_id, state, created_at);
DROP INDEX IF EXISTS sandbox_broker_jobs_claim_idx;
CREATE INDEX sandbox_broker_jobs_claim_idx
    ON sandbox_broker_jobs (state, created_at, job_id)
    WHERE state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');
DROP INDEX IF EXISTS sandbox_broker_jobs_global_state_idx;
CREATE INDEX sandbox_broker_jobs_global_state_idx
    ON sandbox_broker_jobs (state, created_at)
    WHERE state IN (
        'QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING', 'CLEANUP_PENDING'
    );
CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_cancel_overdue_idx
    ON sandbox_broker_jobs (tenant_id, cancellation_deadline_at, job_id)
    WHERE cancel_requested = TRUE
      AND state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');
CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_cleanup_pending_idx
    ON sandbox_broker_jobs (tenant_id, updated_at, job_id)
    WHERE state = 'CLEANUP_PENDING';

-- Fair tenant dispatch state: least-recently-served tenant is selected first.
CREATE TABLE IF NOT EXISTS sandbox_broker_tenant_scheduler (
    tenant_id TEXT PRIMARY KEY,
    last_claimed_at TIMESTAMPTZ,
    total_claims BIGINT NOT NULL DEFAULT 0 CHECK (total_claims >= 0)
);
REVOKE ALL PRIVILEGES ON sandbox_broker_tenant_scheduler
    FROM sandbox_broker_worker, sandbox_broker_supervisor;

INSERT INTO sandbox_broker_tenant_scheduler (tenant_id)
SELECT DISTINCT tenant_id FROM sandbox_broker_jobs
ON CONFLICT (tenant_id) DO NOTHING;

       OR supplied_fingerprint !~ '^[0-9a-f]{64}


CREATE OR REPLACE FUNCTION sandbox_broker_guard_cleanup_finalization()
RETURNS trigger
LANGUAGE plpgsql
AS $guard$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.state <> 'QUEUED' THEN
            RAISE EXCEPTION 'new broker jobs must start in QUEUED';
        END IF;
        RETURN NEW;
    END IF;

    IF current_user <> 'sandbox_broker_supervisor' AND (
        NEW.job_id IS DISTINCT FROM OLD.job_id
        OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
        OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
        OR NEW.request_nonce IS DISTINCT FROM OLD.request_nonce
        OR NEW.request_fingerprint IS DISTINCT FROM OLD.request_fingerprint
        OR (NEW.record - ARRAY['state', 'revision'])
           IS DISTINCT FROM (OLD.record - ARRAY['state', 'revision'])
    ) THEN
        RAISE EXCEPTION 'worker cannot alter immutable broker request identity';
    END IF;

    IF OLD.state IN ('PASS', 'FAIL', 'CANNOT_VERIFY', 'INFRA_ERROR', 'TIMEOUT', 'CANCELLED')
       AND NEW.state IS DISTINCT FROM OLD.state
       AND current_user <> 'sandbox_broker_supervisor' THEN
        RAISE EXCEPTION 'terminal broker states are immutable';
    END IF;

    IF OLD.state = 'CLEANUP_PENDING'
       AND current_user <> 'sandbox_broker_supervisor' THEN
        IF NEW.state <> OLD.state
           OR NEW.outcome_candidate IS DISTINCT FROM OLD.outcome_candidate THEN
            RAISE EXCEPTION 'only cleanup supervisor may finalize or alter pending cleanup';
        END IF;
    END IF;

    IF NEW.state IS DISTINCT FROM OLD.state
       AND current_user <> 'sandbox_broker_supervisor' THEN
        IF NOT (
            (OLD.state = 'QUEUED' AND NEW.state IN ('VALIDATING', 'CANCELLED'))
            OR (OLD.state = 'VALIDATING' AND NEW.state IN ('STARTING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'STARTING' AND NEW.state IN ('RUNNING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'RUNNING' AND NEW.state IN ('COLLECTING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'COLLECTING' AND NEW.state = 'CLEANUP_PENDING')
        ) THEN
            RAISE EXCEPTION 'broker state transition is not permitted for this role';
        END IF;
        IF OLD.state = 'QUEUED' AND NEW.state = 'CANCELLED' THEN
            IF OLD.lease_owner IS NOT NULL OR NEW.lease_owner IS NOT NULL THEN
                RAISE EXCEPTION 'only an unclaimed queued job may be cancelled directly';
            END IF;
        ELSE
            IF OLD.lease_owner IS NULL
               OR OLD.lease_expires_at <= now()
               OR OLD.lease_deadline_at <= now() THEN
                RAISE EXCEPTION 'worker state transition requires a live prior lease';
            END IF;
            IF NEW.state = 'CLEANUP_PENDING' THEN
                IF NEW.lease_owner IS NOT NULL OR NEW.lease_token_hash IS NOT NULL
                   OR NEW.lease_expires_at IS NOT NULL OR NEW.lease_deadline_at IS NOT NULL THEN
                    RAISE EXCEPTION 'cleanup handoff must release the execution lease';
                END IF;
            ELSIF NEW.lease_owner IS DISTINCT FROM OLD.lease_owner
               OR NEW.lease_token_hash IS DISTINCT FROM OLD.lease_token_hash THEN
                RAISE EXCEPTION 'worker transition cannot replace its own lease';
            END IF;
        END IF;
    END IF;

    RETURN NEW;
END;
$guard$;

DROP TRIGGER IF EXISTS sandbox_broker_cleanup_finalization_guard
    ON sandbox_broker_jobs;
CREATE TRIGGER sandbox_broker_cleanup_finalization_guard
    BEFORE INSERT OR UPDATE ON sandbox_broker_jobs
    FOR EACH ROW EXECUTE FUNCTION sandbox_broker_guard_cleanup_finalization();

CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_tenant_state_created_idx
    ON sandbox_broker_jobs (tenant_id, state, created_at);
DROP INDEX IF EXISTS sandbox_broker_jobs_claim_idx;
CREATE INDEX sandbox_broker_jobs_claim_idx
    ON sandbox_broker_jobs (state, created_at, job_id)
    WHERE state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');
DROP INDEX IF EXISTS sandbox_broker_jobs_global_state_idx;
CREATE INDEX sandbox_broker_jobs_global_state_idx
    ON sandbox_broker_jobs (state, created_at)
    WHERE state IN (
        'QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING', 'CLEANUP_PENDING'
    );
CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_cancel_overdue_idx
    ON sandbox_broker_jobs (tenant_id, cancellation_deadline_at, job_id)
    WHERE cancel_requested = TRUE
      AND state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');
CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_cleanup_pending_idx
    ON sandbox_broker_jobs (tenant_id, updated_at, job_id)
    WHERE state = 'CLEANUP_PENDING';

-- Fair tenant dispatch state: least-recently-served tenant is selected first.
CREATE TABLE IF NOT EXISTS sandbox_broker_tenant_scheduler (
    tenant_id TEXT PRIMARY KEY,
    last_claimed_at TIMESTAMPTZ,
    total_claims BIGINT NOT NULL DEFAULT 0 CHECK (total_claims >= 0)
);
REVOKE ALL PRIVILEGES ON sandbox_broker_tenant_scheduler
    FROM sandbox_broker_worker, sandbox_broker_supervisor;

INSERT INTO sandbox_broker_tenant_scheduler (tenant_id)
SELECT DISTINCT tenant_id FROM sandbox_broker_jobs
ON CONFLICT (tenant_id) DO NOTHING;

       OR p_record->>'project_digest' !~ '^[0-9a-f]{64}


CREATE OR REPLACE FUNCTION sandbox_broker_guard_cleanup_finalization()
RETURNS trigger
LANGUAGE plpgsql
AS $guard$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.state <> 'QUEUED' THEN
            RAISE EXCEPTION 'new broker jobs must start in QUEUED';
        END IF;
        RETURN NEW;
    END IF;

    IF current_user <> 'sandbox_broker_supervisor' AND (
        NEW.job_id IS DISTINCT FROM OLD.job_id
        OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
        OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
        OR NEW.request_nonce IS DISTINCT FROM OLD.request_nonce
        OR NEW.request_fingerprint IS DISTINCT FROM OLD.request_fingerprint
        OR (NEW.record - ARRAY['state', 'revision'])
           IS DISTINCT FROM (OLD.record - ARRAY['state', 'revision'])
    ) THEN
        RAISE EXCEPTION 'worker cannot alter immutable broker request identity';
    END IF;

    IF OLD.state IN ('PASS', 'FAIL', 'CANNOT_VERIFY', 'INFRA_ERROR', 'TIMEOUT', 'CANCELLED')
       AND NEW.state IS DISTINCT FROM OLD.state
       AND current_user <> 'sandbox_broker_supervisor' THEN
        RAISE EXCEPTION 'terminal broker states are immutable';
    END IF;

    IF OLD.state = 'CLEANUP_PENDING'
       AND current_user <> 'sandbox_broker_supervisor' THEN
        IF NEW.state <> OLD.state
           OR NEW.outcome_candidate IS DISTINCT FROM OLD.outcome_candidate THEN
            RAISE EXCEPTION 'only cleanup supervisor may finalize or alter pending cleanup';
        END IF;
    END IF;

    IF NEW.state IS DISTINCT FROM OLD.state
       AND current_user <> 'sandbox_broker_supervisor' THEN
        IF NOT (
            (OLD.state = 'QUEUED' AND NEW.state IN ('VALIDATING', 'CANCELLED'))
            OR (OLD.state = 'VALIDATING' AND NEW.state IN ('STARTING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'STARTING' AND NEW.state IN ('RUNNING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'RUNNING' AND NEW.state IN ('COLLECTING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'COLLECTING' AND NEW.state = 'CLEANUP_PENDING')
        ) THEN
            RAISE EXCEPTION 'broker state transition is not permitted for this role';
        END IF;
        IF OLD.state = 'QUEUED' AND NEW.state = 'CANCELLED' THEN
            IF OLD.lease_owner IS NOT NULL OR NEW.lease_owner IS NOT NULL THEN
                RAISE EXCEPTION 'only an unclaimed queued job may be cancelled directly';
            END IF;
        ELSE
            IF OLD.lease_owner IS NULL
               OR OLD.lease_expires_at <= now()
               OR OLD.lease_deadline_at <= now() THEN
                RAISE EXCEPTION 'worker state transition requires a live prior lease';
            END IF;
            IF NEW.state = 'CLEANUP_PENDING' THEN
                IF NEW.lease_owner IS NOT NULL OR NEW.lease_token_hash IS NOT NULL
                   OR NEW.lease_expires_at IS NOT NULL OR NEW.lease_deadline_at IS NOT NULL THEN
                    RAISE EXCEPTION 'cleanup handoff must release the execution lease';
                END IF;
            ELSIF NEW.lease_owner IS DISTINCT FROM OLD.lease_owner
               OR NEW.lease_token_hash IS DISTINCT FROM OLD.lease_token_hash THEN
                RAISE EXCEPTION 'worker transition cannot replace its own lease';
            END IF;
        END IF;
    END IF;

    RETURN NEW;
END;
$guard$;

DROP TRIGGER IF EXISTS sandbox_broker_cleanup_finalization_guard
    ON sandbox_broker_jobs;
CREATE TRIGGER sandbox_broker_cleanup_finalization_guard
    BEFORE INSERT OR UPDATE ON sandbox_broker_jobs
    FOR EACH ROW EXECUTE FUNCTION sandbox_broker_guard_cleanup_finalization();

CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_tenant_state_created_idx
    ON sandbox_broker_jobs (tenant_id, state, created_at);
DROP INDEX IF EXISTS sandbox_broker_jobs_claim_idx;
CREATE INDEX sandbox_broker_jobs_claim_idx
    ON sandbox_broker_jobs (state, created_at, job_id)
    WHERE state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');
DROP INDEX IF EXISTS sandbox_broker_jobs_global_state_idx;
CREATE INDEX sandbox_broker_jobs_global_state_idx
    ON sandbox_broker_jobs (state, created_at)
    WHERE state IN (
        'QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING', 'CLEANUP_PENDING'
    );
CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_cancel_overdue_idx
    ON sandbox_broker_jobs (tenant_id, cancellation_deadline_at, job_id)
    WHERE cancel_requested = TRUE
      AND state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');
CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_cleanup_pending_idx
    ON sandbox_broker_jobs (tenant_id, updated_at, job_id)
    WHERE state = 'CLEANUP_PENDING';

-- Fair tenant dispatch state: least-recently-served tenant is selected first.
CREATE TABLE IF NOT EXISTS sandbox_broker_tenant_scheduler (
    tenant_id TEXT PRIMARY KEY,
    last_claimed_at TIMESTAMPTZ,
    total_claims BIGINT NOT NULL DEFAULT 0 CHECK (total_claims >= 0)
);
REVOKE ALL PRIVILEGES ON sandbox_broker_tenant_scheduler
    FROM sandbox_broker_worker, sandbox_broker_supervisor;

INSERT INTO sandbox_broker_tenant_scheduler (tenant_id)
SELECT DISTINCT tenant_id FROM sandbox_broker_jobs
ON CONFLICT (tenant_id) DO NOTHING;

       OR p_record->>'criteria_digest' !~ '^[0-9a-f]{64}


CREATE OR REPLACE FUNCTION sandbox_broker_guard_cleanup_finalization()
RETURNS trigger
LANGUAGE plpgsql
AS $guard$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.state <> 'QUEUED' THEN
            RAISE EXCEPTION 'new broker jobs must start in QUEUED';
        END IF;
        RETURN NEW;
    END IF;

    IF current_user <> 'sandbox_broker_supervisor' AND (
        NEW.job_id IS DISTINCT FROM OLD.job_id
        OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
        OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
        OR NEW.request_nonce IS DISTINCT FROM OLD.request_nonce
        OR NEW.request_fingerprint IS DISTINCT FROM OLD.request_fingerprint
        OR (NEW.record - ARRAY['state', 'revision'])
           IS DISTINCT FROM (OLD.record - ARRAY['state', 'revision'])
    ) THEN
        RAISE EXCEPTION 'worker cannot alter immutable broker request identity';
    END IF;

    IF OLD.state IN ('PASS', 'FAIL', 'CANNOT_VERIFY', 'INFRA_ERROR', 'TIMEOUT', 'CANCELLED')
       AND NEW.state IS DISTINCT FROM OLD.state
       AND current_user <> 'sandbox_broker_supervisor' THEN
        RAISE EXCEPTION 'terminal broker states are immutable';
    END IF;

    IF OLD.state = 'CLEANUP_PENDING'
       AND current_user <> 'sandbox_broker_supervisor' THEN
        IF NEW.state <> OLD.state
           OR NEW.outcome_candidate IS DISTINCT FROM OLD.outcome_candidate THEN
            RAISE EXCEPTION 'only cleanup supervisor may finalize or alter pending cleanup';
        END IF;
    END IF;

    IF NEW.state IS DISTINCT FROM OLD.state
       AND current_user <> 'sandbox_broker_supervisor' THEN
        IF NOT (
            (OLD.state = 'QUEUED' AND NEW.state IN ('VALIDATING', 'CANCELLED'))
            OR (OLD.state = 'VALIDATING' AND NEW.state IN ('STARTING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'STARTING' AND NEW.state IN ('RUNNING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'RUNNING' AND NEW.state IN ('COLLECTING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'COLLECTING' AND NEW.state = 'CLEANUP_PENDING')
        ) THEN
            RAISE EXCEPTION 'broker state transition is not permitted for this role';
        END IF;
        IF OLD.state = 'QUEUED' AND NEW.state = 'CANCELLED' THEN
            IF OLD.lease_owner IS NOT NULL OR NEW.lease_owner IS NOT NULL THEN
                RAISE EXCEPTION 'only an unclaimed queued job may be cancelled directly';
            END IF;
        ELSE
            IF OLD.lease_owner IS NULL
               OR OLD.lease_expires_at <= now()
               OR OLD.lease_deadline_at <= now() THEN
                RAISE EXCEPTION 'worker state transition requires a live prior lease';
            END IF;
            IF NEW.state = 'CLEANUP_PENDING' THEN
                IF NEW.lease_owner IS NOT NULL OR NEW.lease_token_hash IS NOT NULL
                   OR NEW.lease_expires_at IS NOT NULL OR NEW.lease_deadline_at IS NOT NULL THEN
                    RAISE EXCEPTION 'cleanup handoff must release the execution lease';
                END IF;
            ELSIF NEW.lease_owner IS DISTINCT FROM OLD.lease_owner
               OR NEW.lease_token_hash IS DISTINCT FROM OLD.lease_token_hash THEN
                RAISE EXCEPTION 'worker transition cannot replace its own lease';
            END IF;
        END IF;
    END IF;

    RETURN NEW;
END;
$guard$;

DROP TRIGGER IF EXISTS sandbox_broker_cleanup_finalization_guard
    ON sandbox_broker_jobs;
CREATE TRIGGER sandbox_broker_cleanup_finalization_guard
    BEFORE INSERT OR UPDATE ON sandbox_broker_jobs
    FOR EACH ROW EXECUTE FUNCTION sandbox_broker_guard_cleanup_finalization();

CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_tenant_state_created_idx
    ON sandbox_broker_jobs (tenant_id, state, created_at);
DROP INDEX IF EXISTS sandbox_broker_jobs_claim_idx;
CREATE INDEX sandbox_broker_jobs_claim_idx
    ON sandbox_broker_jobs (state, created_at, job_id)
    WHERE state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');
DROP INDEX IF EXISTS sandbox_broker_jobs_global_state_idx;
CREATE INDEX sandbox_broker_jobs_global_state_idx
    ON sandbox_broker_jobs (state, created_at)
    WHERE state IN (
        'QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING', 'CLEANUP_PENDING'
    );
CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_cancel_overdue_idx
    ON sandbox_broker_jobs (tenant_id, cancellation_deadline_at, job_id)
    WHERE cancel_requested = TRUE
      AND state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');
CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_cleanup_pending_idx
    ON sandbox_broker_jobs (tenant_id, updated_at, job_id)
    WHERE state = 'CLEANUP_PENDING';

-- Fair tenant dispatch state: least-recently-served tenant is selected first.
CREATE TABLE IF NOT EXISTS sandbox_broker_tenant_scheduler (
    tenant_id TEXT PRIMARY KEY,
    last_claimed_at TIMESTAMPTZ,
    total_claims BIGINT NOT NULL DEFAULT 0 CHECK (total_claims >= 0)
);
REVOKE ALL PRIVILEGES ON sandbox_broker_tenant_scheduler
    FROM sandbox_broker_worker, sandbox_broker_supervisor;

INSERT INTO sandbox_broker_tenant_scheduler (tenant_id)
SELECT DISTINCT tenant_id FROM sandbox_broker_jobs
ON CONFLICT (tenant_id) DO NOTHING;

       OR p_record->>'harness_digest' !~ '^[0-9a-f]{64}


CREATE OR REPLACE FUNCTION sandbox_broker_guard_cleanup_finalization()
RETURNS trigger
LANGUAGE plpgsql
AS $guard$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.state <> 'QUEUED' THEN
            RAISE EXCEPTION 'new broker jobs must start in QUEUED';
        END IF;
        RETURN NEW;
    END IF;

    IF current_user <> 'sandbox_broker_supervisor' AND (
        NEW.job_id IS DISTINCT FROM OLD.job_id
        OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
        OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
        OR NEW.request_nonce IS DISTINCT FROM OLD.request_nonce
        OR NEW.request_fingerprint IS DISTINCT FROM OLD.request_fingerprint
        OR (NEW.record - ARRAY['state', 'revision'])
           IS DISTINCT FROM (OLD.record - ARRAY['state', 'revision'])
    ) THEN
        RAISE EXCEPTION 'worker cannot alter immutable broker request identity';
    END IF;

    IF OLD.state IN ('PASS', 'FAIL', 'CANNOT_VERIFY', 'INFRA_ERROR', 'TIMEOUT', 'CANCELLED')
       AND NEW.state IS DISTINCT FROM OLD.state
       AND current_user <> 'sandbox_broker_supervisor' THEN
        RAISE EXCEPTION 'terminal broker states are immutable';
    END IF;

    IF OLD.state = 'CLEANUP_PENDING'
       AND current_user <> 'sandbox_broker_supervisor' THEN
        IF NEW.state <> OLD.state
           OR NEW.outcome_candidate IS DISTINCT FROM OLD.outcome_candidate THEN
            RAISE EXCEPTION 'only cleanup supervisor may finalize or alter pending cleanup';
        END IF;
    END IF;

    IF NEW.state IS DISTINCT FROM OLD.state
       AND current_user <> 'sandbox_broker_supervisor' THEN
        IF NOT (
            (OLD.state = 'QUEUED' AND NEW.state IN ('VALIDATING', 'CANCELLED'))
            OR (OLD.state = 'VALIDATING' AND NEW.state IN ('STARTING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'STARTING' AND NEW.state IN ('RUNNING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'RUNNING' AND NEW.state IN ('COLLECTING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'COLLECTING' AND NEW.state = 'CLEANUP_PENDING')
        ) THEN
            RAISE EXCEPTION 'broker state transition is not permitted for this role';
        END IF;
        IF OLD.state = 'QUEUED' AND NEW.state = 'CANCELLED' THEN
            IF OLD.lease_owner IS NOT NULL OR NEW.lease_owner IS NOT NULL THEN
                RAISE EXCEPTION 'only an unclaimed queued job may be cancelled directly';
            END IF;
        ELSE
            IF OLD.lease_owner IS NULL
               OR OLD.lease_expires_at <= now()
               OR OLD.lease_deadline_at <= now() THEN
                RAISE EXCEPTION 'worker state transition requires a live prior lease';
            END IF;
            IF NEW.state = 'CLEANUP_PENDING' THEN
                IF NEW.lease_owner IS NOT NULL OR NEW.lease_token_hash IS NOT NULL
                   OR NEW.lease_expires_at IS NOT NULL OR NEW.lease_deadline_at IS NOT NULL THEN
                    RAISE EXCEPTION 'cleanup handoff must release the execution lease';
                END IF;
            ELSIF NEW.lease_owner IS DISTINCT FROM OLD.lease_owner
               OR NEW.lease_token_hash IS DISTINCT FROM OLD.lease_token_hash THEN
                RAISE EXCEPTION 'worker transition cannot replace its own lease';
            END IF;
        END IF;
    END IF;

    RETURN NEW;
END;
$guard$;

DROP TRIGGER IF EXISTS sandbox_broker_cleanup_finalization_guard
    ON sandbox_broker_jobs;
CREATE TRIGGER sandbox_broker_cleanup_finalization_guard
    BEFORE INSERT OR UPDATE ON sandbox_broker_jobs
    FOR EACH ROW EXECUTE FUNCTION sandbox_broker_guard_cleanup_finalization();

CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_tenant_state_created_idx
    ON sandbox_broker_jobs (tenant_id, state, created_at);
DROP INDEX IF EXISTS sandbox_broker_jobs_claim_idx;
CREATE INDEX sandbox_broker_jobs_claim_idx
    ON sandbox_broker_jobs (state, created_at, job_id)
    WHERE state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');
DROP INDEX IF EXISTS sandbox_broker_jobs_global_state_idx;
CREATE INDEX sandbox_broker_jobs_global_state_idx
    ON sandbox_broker_jobs (state, created_at)
    WHERE state IN (
        'QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING', 'CLEANUP_PENDING'
    );
CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_cancel_overdue_idx
    ON sandbox_broker_jobs (tenant_id, cancellation_deadline_at, job_id)
    WHERE cancel_requested = TRUE
      AND state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');
CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_cleanup_pending_idx
    ON sandbox_broker_jobs (tenant_id, updated_at, job_id)
    WHERE state = 'CLEANUP_PENDING';

-- Fair tenant dispatch state: least-recently-served tenant is selected first.
CREATE TABLE IF NOT EXISTS sandbox_broker_tenant_scheduler (
    tenant_id TEXT PRIMARY KEY,
    last_claimed_at TIMESTAMPTZ,
    total_claims BIGINT NOT NULL DEFAULT 0 CHECK (total_claims >= 0)
);
REVOKE ALL PRIVILEGES ON sandbox_broker_tenant_scheduler
    FROM sandbox_broker_worker, sandbox_broker_supervisor;

INSERT INTO sandbox_broker_tenant_scheduler (tenant_id)
SELECT DISTINCT tenant_id FROM sandbox_broker_jobs
ON CONFLICT (tenant_id) DO NOTHING;

       OR p_record->>'dsl_version' <> '1'
       OR p_record->>'resource_profile_version' <> 'discord-small-v1'
       OR (p_record->>'bundle_size_bytes') !~ '^[0-9]+


CREATE OR REPLACE FUNCTION sandbox_broker_guard_cleanup_finalization()
RETURNS trigger
LANGUAGE plpgsql
AS $guard$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.state <> 'QUEUED' THEN
            RAISE EXCEPTION 'new broker jobs must start in QUEUED';
        END IF;
        RETURN NEW;
    END IF;

    IF current_user <> 'sandbox_broker_supervisor' AND (
        NEW.job_id IS DISTINCT FROM OLD.job_id
        OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
        OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
        OR NEW.request_nonce IS DISTINCT FROM OLD.request_nonce
        OR NEW.request_fingerprint IS DISTINCT FROM OLD.request_fingerprint
        OR (NEW.record - ARRAY['state', 'revision'])
           IS DISTINCT FROM (OLD.record - ARRAY['state', 'revision'])
    ) THEN
        RAISE EXCEPTION 'worker cannot alter immutable broker request identity';
    END IF;

    IF OLD.state IN ('PASS', 'FAIL', 'CANNOT_VERIFY', 'INFRA_ERROR', 'TIMEOUT', 'CANCELLED')
       AND NEW.state IS DISTINCT FROM OLD.state
       AND current_user <> 'sandbox_broker_supervisor' THEN
        RAISE EXCEPTION 'terminal broker states are immutable';
    END IF;

    IF OLD.state = 'CLEANUP_PENDING'
       AND current_user <> 'sandbox_broker_supervisor' THEN
        IF NEW.state <> OLD.state
           OR NEW.outcome_candidate IS DISTINCT FROM OLD.outcome_candidate THEN
            RAISE EXCEPTION 'only cleanup supervisor may finalize or alter pending cleanup';
        END IF;
    END IF;

    IF NEW.state IS DISTINCT FROM OLD.state
       AND current_user <> 'sandbox_broker_supervisor' THEN
        IF NOT (
            (OLD.state = 'QUEUED' AND NEW.state IN ('VALIDATING', 'CANCELLED'))
            OR (OLD.state = 'VALIDATING' AND NEW.state IN ('STARTING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'STARTING' AND NEW.state IN ('RUNNING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'RUNNING' AND NEW.state IN ('COLLECTING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'COLLECTING' AND NEW.state = 'CLEANUP_PENDING')
        ) THEN
            RAISE EXCEPTION 'broker state transition is not permitted for this role';
        END IF;
        IF OLD.state = 'QUEUED' AND NEW.state = 'CANCELLED' THEN
            IF OLD.lease_owner IS NOT NULL OR NEW.lease_owner IS NOT NULL THEN
                RAISE EXCEPTION 'only an unclaimed queued job may be cancelled directly';
            END IF;
        ELSE
            IF OLD.lease_owner IS NULL
               OR OLD.lease_expires_at <= now()
               OR OLD.lease_deadline_at <= now() THEN
                RAISE EXCEPTION 'worker state transition requires a live prior lease';
            END IF;
            IF NEW.state = 'CLEANUP_PENDING' THEN
                IF NEW.lease_owner IS NOT NULL OR NEW.lease_token_hash IS NOT NULL
                   OR NEW.lease_expires_at IS NOT NULL OR NEW.lease_deadline_at IS NOT NULL THEN
                    RAISE EXCEPTION 'cleanup handoff must release the execution lease';
                END IF;
            ELSIF NEW.lease_owner IS DISTINCT FROM OLD.lease_owner
               OR NEW.lease_token_hash IS DISTINCT FROM OLD.lease_token_hash THEN
                RAISE EXCEPTION 'worker transition cannot replace its own lease';
            END IF;
        END IF;
    END IF;

    RETURN NEW;
END;
$guard$;

DROP TRIGGER IF EXISTS sandbox_broker_cleanup_finalization_guard
    ON sandbox_broker_jobs;
CREATE TRIGGER sandbox_broker_cleanup_finalization_guard
    BEFORE INSERT OR UPDATE ON sandbox_broker_jobs
    FOR EACH ROW EXECUTE FUNCTION sandbox_broker_guard_cleanup_finalization();

CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_tenant_state_created_idx
    ON sandbox_broker_jobs (tenant_id, state, created_at);
DROP INDEX IF EXISTS sandbox_broker_jobs_claim_idx;
CREATE INDEX sandbox_broker_jobs_claim_idx
    ON sandbox_broker_jobs (state, created_at, job_id)
    WHERE state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');
DROP INDEX IF EXISTS sandbox_broker_jobs_global_state_idx;
CREATE INDEX sandbox_broker_jobs_global_state_idx
    ON sandbox_broker_jobs (state, created_at)
    WHERE state IN (
        'QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING', 'CLEANUP_PENDING'
    );
CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_cancel_overdue_idx
    ON sandbox_broker_jobs (tenant_id, cancellation_deadline_at, job_id)
    WHERE cancel_requested = TRUE
      AND state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');
CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_cleanup_pending_idx
    ON sandbox_broker_jobs (tenant_id, updated_at, job_id)
    WHERE state = 'CLEANUP_PENDING';

-- Fair tenant dispatch state: least-recently-served tenant is selected first.
CREATE TABLE IF NOT EXISTS sandbox_broker_tenant_scheduler (
    tenant_id TEXT PRIMARY KEY,
    last_claimed_at TIMESTAMPTZ,
    total_claims BIGINT NOT NULL DEFAULT 0 CHECK (total_claims >= 0)
);
REVOKE ALL PRIVILEGES ON sandbox_broker_tenant_scheduler
    FROM sandbox_broker_worker, sandbox_broker_supervisor;

INSERT INTO sandbox_broker_tenant_scheduler (tenant_id)
SELECT DISTINCT tenant_id FROM sandbox_broker_jobs
ON CONFLICT (tenant_id) DO NOTHING;

       OR (p_record->>'bundle_size_bytes')::BIGINT NOT BETWEEN 1 AND 20971520
       OR p_record->>'harness_version' !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}


CREATE OR REPLACE FUNCTION sandbox_broker_guard_cleanup_finalization()
RETURNS trigger
LANGUAGE plpgsql
AS $guard$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.state <> 'QUEUED' THEN
            RAISE EXCEPTION 'new broker jobs must start in QUEUED';
        END IF;
        RETURN NEW;
    END IF;

    IF current_user <> 'sandbox_broker_supervisor' AND (
        NEW.job_id IS DISTINCT FROM OLD.job_id
        OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
        OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
        OR NEW.request_nonce IS DISTINCT FROM OLD.request_nonce
        OR NEW.request_fingerprint IS DISTINCT FROM OLD.request_fingerprint
        OR (NEW.record - ARRAY['state', 'revision'])
           IS DISTINCT FROM (OLD.record - ARRAY['state', 'revision'])
    ) THEN
        RAISE EXCEPTION 'worker cannot alter immutable broker request identity';
    END IF;

    IF OLD.state IN ('PASS', 'FAIL', 'CANNOT_VERIFY', 'INFRA_ERROR', 'TIMEOUT', 'CANCELLED')
       AND NEW.state IS DISTINCT FROM OLD.state
       AND current_user <> 'sandbox_broker_supervisor' THEN
        RAISE EXCEPTION 'terminal broker states are immutable';
    END IF;

    IF OLD.state = 'CLEANUP_PENDING'
       AND current_user <> 'sandbox_broker_supervisor' THEN
        IF NEW.state <> OLD.state
           OR NEW.outcome_candidate IS DISTINCT FROM OLD.outcome_candidate THEN
            RAISE EXCEPTION 'only cleanup supervisor may finalize or alter pending cleanup';
        END IF;
    END IF;

    IF NEW.state IS DISTINCT FROM OLD.state
       AND current_user <> 'sandbox_broker_supervisor' THEN
        IF NOT (
            (OLD.state = 'QUEUED' AND NEW.state IN ('VALIDATING', 'CANCELLED'))
            OR (OLD.state = 'VALIDATING' AND NEW.state IN ('STARTING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'STARTING' AND NEW.state IN ('RUNNING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'RUNNING' AND NEW.state IN ('COLLECTING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'COLLECTING' AND NEW.state = 'CLEANUP_PENDING')
        ) THEN
            RAISE EXCEPTION 'broker state transition is not permitted for this role';
        END IF;
        IF OLD.state = 'QUEUED' AND NEW.state = 'CANCELLED' THEN
            IF OLD.lease_owner IS NOT NULL OR NEW.lease_owner IS NOT NULL THEN
                RAISE EXCEPTION 'only an unclaimed queued job may be cancelled directly';
            END IF;
        ELSE
            IF OLD.lease_owner IS NULL
               OR OLD.lease_expires_at <= now()
               OR OLD.lease_deadline_at <= now() THEN
                RAISE EXCEPTION 'worker state transition requires a live prior lease';
            END IF;
            IF NEW.state = 'CLEANUP_PENDING' THEN
                IF NEW.lease_owner IS NOT NULL OR NEW.lease_token_hash IS NOT NULL
                   OR NEW.lease_expires_at IS NOT NULL OR NEW.lease_deadline_at IS NOT NULL THEN
                    RAISE EXCEPTION 'cleanup handoff must release the execution lease';
                END IF;
            ELSIF NEW.lease_owner IS DISTINCT FROM OLD.lease_owner
               OR NEW.lease_token_hash IS DISTINCT FROM OLD.lease_token_hash THEN
                RAISE EXCEPTION 'worker transition cannot replace its own lease';
            END IF;
        END IF;
    END IF;

    RETURN NEW;
END;
$guard$;

DROP TRIGGER IF EXISTS sandbox_broker_cleanup_finalization_guard
    ON sandbox_broker_jobs;
CREATE TRIGGER sandbox_broker_cleanup_finalization_guard
    BEFORE INSERT OR UPDATE ON sandbox_broker_jobs
    FOR EACH ROW EXECUTE FUNCTION sandbox_broker_guard_cleanup_finalization();

CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_tenant_state_created_idx
    ON sandbox_broker_jobs (tenant_id, state, created_at);
DROP INDEX IF EXISTS sandbox_broker_jobs_claim_idx;
CREATE INDEX sandbox_broker_jobs_claim_idx
    ON sandbox_broker_jobs (state, created_at, job_id)
    WHERE state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');
DROP INDEX IF EXISTS sandbox_broker_jobs_global_state_idx;
CREATE INDEX sandbox_broker_jobs_global_state_idx
    ON sandbox_broker_jobs (state, created_at)
    WHERE state IN (
        'QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING', 'CLEANUP_PENDING'
    );
CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_cancel_overdue_idx
    ON sandbox_broker_jobs (tenant_id, cancellation_deadline_at, job_id)
    WHERE cancel_requested = TRUE
      AND state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');
CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_cleanup_pending_idx
    ON sandbox_broker_jobs (tenant_id, updated_at, job_id)
    WHERE state = 'CLEANUP_PENDING';

-- Fair tenant dispatch state: least-recently-served tenant is selected first.
CREATE TABLE IF NOT EXISTS sandbox_broker_tenant_scheduler (
    tenant_id TEXT PRIMARY KEY,
    last_claimed_at TIMESTAMPTZ,
    total_claims BIGINT NOT NULL DEFAULT 0 CHECK (total_claims >= 0)
);
REVOKE ALL PRIVILEGES ON sandbox_broker_tenant_scheduler
    FROM sandbox_broker_worker, sandbox_broker_supervisor;

INSERT INTO sandbox_broker_tenant_scheduler (tenant_id)
SELECT DISTINCT tenant_id FROM sandbox_broker_jobs
ON CONFLICT (tenant_id) DO NOTHING;

       OR p_record->>'issued_at' !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T'
       OR p_record->>'expires_at' !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T' THEN
        RAISE EXCEPTION 'broker job record violates admission policy'
            USING ERRCODE = '22023';
    END IF;

    PERFORM pg_advisory_xact_lock(
        hashtextextended('sandbox-broker-global-admission', 0)
    );
    PERFORM pg_advisory_xact_lock(hashtextextended(bound_tenant, 0));

    SELECT j.record INTO existing_record
    FROM public.sandbox_broker_jobs AS j
    WHERE j.tenant_id = bound_tenant
      AND j.idempotency_key = supplied_idempotency_key
    FOR UPDATE;

    IF existing_record IS NOT NULL THEN
        IF existing_record->>'request_fingerprint' <> supplied_fingerprint THEN
            RAISE EXCEPTION 'idempotency key belongs to a different request'
                USING ERRCODE = '23505';
        END IF;
        RETURN QUERY SELECT existing_record, FALSE;
        RETURN;
    END IF;

    SELECT count(*) INTO global_active_count
    FROM public.sandbox_broker_jobs
    WHERE state IN (
        'QUEUED', 'VALIDATING', 'STARTING', 'RUNNING',
        'COLLECTING', 'CLEANUP_PENDING'
    );
    IF global_active_count >= 1000 THEN
        RAISE EXCEPTION 'broker global active-job quota exceeded'
            USING ERRCODE = '54000';
    END IF;

    SELECT count(*) INTO tenant_active_count
    FROM public.sandbox_broker_jobs
    WHERE tenant_id = bound_tenant
      AND state IN (
          'QUEUED', 'VALIDATING', 'STARTING', 'RUNNING',
          'COLLECTING', 'CLEANUP_PENDING'
      );
    IF tenant_active_count >= 3 THEN
        RAISE EXCEPTION 'tenant active-job quota exceeded'
            USING ERRCODE = '54000';
    END IF;

    INSERT INTO public.sandbox_broker_jobs (
        job_id, tenant_id, idempotency_key, request_nonce,
        request_fingerprint, state, revision, record
    ) VALUES (
        supplied_job_id, bound_tenant, supplied_idempotency_key, supplied_nonce,
        supplied_fingerprint, 'QUEUED', 0, p_record
    );

    INSERT INTO public.sandbox_broker_tenant_scheduler (tenant_id)
    VALUES (bound_tenant)
    ON CONFLICT (tenant_id) DO NOTHING;

    RETURN QUERY SELECT p_record, TRUE;
END;
$tenant_accept$;
GRANT CREATE ON SCHEMA public TO sandbox_broker_api_owner;
ALTER FUNCTION sandbox_broker_accept_own_job(JSONB) OWNER TO sandbox_broker_api_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_api_owner;
REVOKE ALL ON FUNCTION sandbox_broker_accept_own_job(JSONB)
    FROM PUBLIC, sandbox_broker_worker, sandbox_broker_supervisor;
GRANT EXECUTE ON FUNCTION sandbox_broker_accept_own_job(JSONB)
    TO sandbox_broker_worker;



CREATE OR REPLACE FUNCTION sandbox_broker_guard_cleanup_finalization()
RETURNS trigger
LANGUAGE plpgsql
AS $guard$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.state <> 'QUEUED' THEN
            RAISE EXCEPTION 'new broker jobs must start in QUEUED';
        END IF;
        RETURN NEW;
    END IF;

    IF current_user <> 'sandbox_broker_supervisor' AND (
        NEW.job_id IS DISTINCT FROM OLD.job_id
        OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
        OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
        OR NEW.request_nonce IS DISTINCT FROM OLD.request_nonce
        OR NEW.request_fingerprint IS DISTINCT FROM OLD.request_fingerprint
        OR (NEW.record - ARRAY['state', 'revision'])
           IS DISTINCT FROM (OLD.record - ARRAY['state', 'revision'])
    ) THEN
        RAISE EXCEPTION 'worker cannot alter immutable broker request identity';
    END IF;

    IF OLD.state IN ('PASS', 'FAIL', 'CANNOT_VERIFY', 'INFRA_ERROR', 'TIMEOUT', 'CANCELLED')
       AND NEW.state IS DISTINCT FROM OLD.state
       AND current_user <> 'sandbox_broker_supervisor' THEN
        RAISE EXCEPTION 'terminal broker states are immutable';
    END IF;

    IF OLD.state = 'CLEANUP_PENDING'
       AND current_user <> 'sandbox_broker_supervisor' THEN
        IF NEW.state <> OLD.state
           OR NEW.outcome_candidate IS DISTINCT FROM OLD.outcome_candidate THEN
            RAISE EXCEPTION 'only cleanup supervisor may finalize or alter pending cleanup';
        END IF;
    END IF;

    IF NEW.state IS DISTINCT FROM OLD.state
       AND current_user <> 'sandbox_broker_supervisor' THEN
        IF NOT (
            (OLD.state = 'QUEUED' AND NEW.state IN ('VALIDATING', 'CANCELLED'))
            OR (OLD.state = 'VALIDATING' AND NEW.state IN ('STARTING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'STARTING' AND NEW.state IN ('RUNNING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'RUNNING' AND NEW.state IN ('COLLECTING', 'CLEANUP_PENDING'))
            OR (OLD.state = 'COLLECTING' AND NEW.state = 'CLEANUP_PENDING')
        ) THEN
            RAISE EXCEPTION 'broker state transition is not permitted for this role';
        END IF;
        IF OLD.state = 'QUEUED' AND NEW.state = 'CANCELLED' THEN
            IF OLD.lease_owner IS NOT NULL OR NEW.lease_owner IS NOT NULL THEN
                RAISE EXCEPTION 'only an unclaimed queued job may be cancelled directly';
            END IF;
        ELSE
            IF OLD.lease_owner IS NULL
               OR OLD.lease_expires_at <= now()
               OR OLD.lease_deadline_at <= now() THEN
                RAISE EXCEPTION 'worker state transition requires a live prior lease';
            END IF;
            IF NEW.state = 'CLEANUP_PENDING' THEN
                IF NEW.lease_owner IS NOT NULL OR NEW.lease_token_hash IS NOT NULL
                   OR NEW.lease_expires_at IS NOT NULL OR NEW.lease_deadline_at IS NOT NULL THEN
                    RAISE EXCEPTION 'cleanup handoff must release the execution lease';
                END IF;
            ELSIF NEW.lease_owner IS DISTINCT FROM OLD.lease_owner
               OR NEW.lease_token_hash IS DISTINCT FROM OLD.lease_token_hash THEN
                RAISE EXCEPTION 'worker transition cannot replace its own lease';
            END IF;
        END IF;
    END IF;

    RETURN NEW;
END;
$guard$;

DROP TRIGGER IF EXISTS sandbox_broker_cleanup_finalization_guard
    ON sandbox_broker_jobs;
CREATE TRIGGER sandbox_broker_cleanup_finalization_guard
    BEFORE INSERT OR UPDATE ON sandbox_broker_jobs
    FOR EACH ROW EXECUTE FUNCTION sandbox_broker_guard_cleanup_finalization();

CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_tenant_state_created_idx
    ON sandbox_broker_jobs (tenant_id, state, created_at);
DROP INDEX IF EXISTS sandbox_broker_jobs_claim_idx;
CREATE INDEX sandbox_broker_jobs_claim_idx
    ON sandbox_broker_jobs (state, created_at, job_id)
    WHERE state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');
DROP INDEX IF EXISTS sandbox_broker_jobs_global_state_idx;
CREATE INDEX sandbox_broker_jobs_global_state_idx
    ON sandbox_broker_jobs (state, created_at)
    WHERE state IN (
        'QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING', 'CLEANUP_PENDING'
    );
CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_cancel_overdue_idx
    ON sandbox_broker_jobs (tenant_id, cancellation_deadline_at, job_id)
    WHERE cancel_requested = TRUE
      AND state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');
CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_cleanup_pending_idx
    ON sandbox_broker_jobs (tenant_id, updated_at, job_id)
    WHERE state = 'CLEANUP_PENDING';

-- Fair tenant dispatch state: least-recently-served tenant is selected first.
CREATE TABLE IF NOT EXISTS sandbox_broker_tenant_scheduler (
    tenant_id TEXT PRIMARY KEY,
    last_claimed_at TIMESTAMPTZ,
    total_claims BIGINT NOT NULL DEFAULT 0 CHECK (total_claims >= 0)
);
REVOKE ALL PRIVILEGES ON sandbox_broker_tenant_scheduler
    FROM sandbox_broker_worker, sandbox_broker_supervisor;

INSERT INTO sandbox_broker_tenant_scheduler (tenant_id)
SELECT DISTINCT tenant_id FROM sandbox_broker_jobs
ON CONFLICT (tenant_id) DO NOTHING;
