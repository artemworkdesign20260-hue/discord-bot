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
        (lease_owner IS NULL AND lease_token_hash IS NULL AND lease_expires_at IS NULL
         AND lease_deadline_at IS NULL)
        OR
        (lease_owner IS NOT NULL AND lease_token_hash IS NOT NULL
         AND lease_token_hash ~ '^[0-9a-f]{64}
    )
);

-- Add columns and constraints defensively if the initial table was created by
-- an earlier draft of this migration.
ALTER TABLE sandbox_broker_jobs
    ADD COLUMN IF NOT EXISTS lease_owner TEXT,
    ADD COLUMN IF NOT EXISTS lease_token_hash CHAR(64),
    ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS lease_deadline_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS attempt_count INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS cancel_requested BOOLEAN NOT NULL DEFAULT FALSE;

-- Preserve compatibility with an earlier draft schema: existing leases get
-- no more than their already-promised expiry as their absolute deadline.
UPDATE sandbox_broker_jobs
SET lease_deadline_at = lease_expires_at
WHERE lease_owner IS NOT NULL AND lease_deadline_at IS NULL;

ALTER TABLE sandbox_broker_jobs
    DROP CONSTRAINT IF EXISTS sandbox_broker_jobs_attempt_count_check;
ALTER TABLE sandbox_broker_jobs
    ADD CONSTRAINT sandbox_broker_jobs_attempt_count_check
    CHECK (attempt_count >= 0);

ALTER TABLE sandbox_broker_jobs
    DROP CONSTRAINT IF EXISTS sandbox_broker_jobs_lease_shape_check;
ALTER TABLE sandbox_broker_jobs
    ADD CONSTRAINT sandbox_broker_jobs_lease_shape_check CHECK (
        (lease_owner IS NULL AND lease_token_hash IS NULL AND lease_expires_at IS NULL
         AND lease_deadline_at IS NULL)
        OR
        (lease_owner IS NOT NULL AND lease_token_hash IS NOT NULL
         AND lease_token_hash ~ '^[0-9a-f]{64}
    );

CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_tenant_state_created_idx
    ON sandbox_broker_jobs (tenant_id, state, created_at);

CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_claim_idx
    ON sandbox_broker_jobs (state, created_at, job_id)
    WHERE state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');

-- Supports bounded global admission checks over active jobs.
CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_global_state_idx
    ON sandbox_broker_jobs (state, created_at)
    WHERE state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');


-- Round-robin tenant dispatch state. A tenant is selected by least-recently
-- served timestamp; scheduler rows are locked with SKIP LOCKED by claimers.
CREATE TABLE IF NOT EXISTS sandbox_broker_tenant_scheduler (
    tenant_id TEXT PRIMARY KEY,
    last_claimed_at TIMESTAMPTZ,
    total_claims BIGINT NOT NULL DEFAULT 0 CHECK (total_claims >= 0)
);

INSERT INTO sandbox_broker_tenant_scheduler (tenant_id)
SELECT DISTINCT tenant_id FROM sandbox_broker_jobs
ON CONFLICT (tenant_id) DO NOTHING;

         AND lease_expires_at IS NOT NULL AND lease_deadline_at IS NOT NULL
         AND lease_deadline_at >= lease_expires_at)
    )
);

-- Add columns and constraints defensively if the initial table was created by
-- an earlier draft of this migration.
ALTER TABLE sandbox_broker_jobs
    ADD COLUMN IF NOT EXISTS lease_owner TEXT,
    ADD COLUMN IF NOT EXISTS lease_token_hash CHAR(64),
    ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS lease_deadline_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS attempt_count INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS cancel_requested BOOLEAN NOT NULL DEFAULT FALSE;

-- Preserve compatibility with an earlier draft schema: existing leases get
-- no more than their already-promised expiry as their absolute deadline.
UPDATE sandbox_broker_jobs
SET lease_deadline_at = lease_expires_at
WHERE lease_owner IS NOT NULL AND lease_deadline_at IS NULL;

ALTER TABLE sandbox_broker_jobs
    DROP CONSTRAINT IF EXISTS sandbox_broker_jobs_attempt_count_check;
ALTER TABLE sandbox_broker_jobs
    ADD CONSTRAINT sandbox_broker_jobs_attempt_count_check
    CHECK (attempt_count >= 0);

ALTER TABLE sandbox_broker_jobs
    DROP CONSTRAINT IF EXISTS sandbox_broker_jobs_lease_shape_check;
ALTER TABLE sandbox_broker_jobs
    ADD CONSTRAINT sandbox_broker_jobs_lease_shape_check CHECK (
        (lease_owner IS NULL AND lease_token_hash IS NULL AND lease_expires_at IS NULL)
        OR
        (lease_owner IS NOT NULL AND lease_token_hash IS NOT NULL
         AND lease_token_hash ~ '^[0-9a-f]{64}$'
         AND lease_expires_at IS NOT NULL)
    );

CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_tenant_state_created_idx
    ON sandbox_broker_jobs (tenant_id, state, created_at);

CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_claim_idx
    ON sandbox_broker_jobs (state, created_at, job_id)
    WHERE state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');

-- Supports bounded global admission checks over active jobs.
CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_global_state_idx
    ON sandbox_broker_jobs (state, created_at)
    WHERE state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');


-- Round-robin tenant dispatch state. A tenant is selected by least-recently
-- served timestamp; scheduler rows are locked with SKIP LOCKED by claimers.
CREATE TABLE IF NOT EXISTS sandbox_broker_tenant_scheduler (
    tenant_id TEXT PRIMARY KEY,
    last_claimed_at TIMESTAMPTZ,
    total_claims BIGINT NOT NULL DEFAULT 0 CHECK (total_claims >= 0)
);

INSERT INTO sandbox_broker_tenant_scheduler (tenant_id)
SELECT DISTINCT tenant_id FROM sandbox_broker_jobs
ON CONFLICT (tenant_id) DO NOTHING;

         AND lease_expires_at IS NOT NULL AND lease_deadline_at IS NOT NULL
         AND lease_deadline_at >= lease_expires_at)
    );

CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_tenant_state_created_idx
    ON sandbox_broker_jobs (tenant_id, state, created_at);

CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_claim_idx
    ON sandbox_broker_jobs (state, created_at, job_id)
    WHERE state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');

-- Supports bounded global admission checks over active jobs.
CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_global_state_idx
    ON sandbox_broker_jobs (state, created_at)
    WHERE state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');


-- Round-robin tenant dispatch state. A tenant is selected by least-recently
-- served timestamp; scheduler rows are locked with SKIP LOCKED by claimers.
CREATE TABLE IF NOT EXISTS sandbox_broker_tenant_scheduler (
    tenant_id TEXT PRIMARY KEY,
    last_claimed_at TIMESTAMPTZ,
    total_claims BIGINT NOT NULL DEFAULT 0 CHECK (total_claims >= 0)
);

INSERT INTO sandbox_broker_tenant_scheduler (tenant_id)
SELECT DISTINCT tenant_id FROM sandbox_broker_jobs
ON CONFLICT (tenant_id) DO NOTHING;

         AND lease_expires_at IS NOT NULL AND lease_deadline_at IS NOT NULL
         AND lease_deadline_at >= lease_expires_at)
    )
);

-- Add columns and constraints defensively if the initial table was created by
-- an earlier draft of this migration.
ALTER TABLE sandbox_broker_jobs
    ADD COLUMN IF NOT EXISTS lease_owner TEXT,
    ADD COLUMN IF NOT EXISTS lease_token_hash CHAR(64),
    ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS lease_deadline_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS attempt_count INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS cancel_requested BOOLEAN NOT NULL DEFAULT FALSE;

-- Preserve compatibility with an earlier draft schema: existing leases get
-- no more than their already-promised expiry as their absolute deadline.
UPDATE sandbox_broker_jobs
SET lease_deadline_at = lease_expires_at
WHERE lease_owner IS NOT NULL AND lease_deadline_at IS NULL;

ALTER TABLE sandbox_broker_jobs
    DROP CONSTRAINT IF EXISTS sandbox_broker_jobs_attempt_count_check;
ALTER TABLE sandbox_broker_jobs
    ADD CONSTRAINT sandbox_broker_jobs_attempt_count_check
    CHECK (attempt_count >= 0);

ALTER TABLE sandbox_broker_jobs
    DROP CONSTRAINT IF EXISTS sandbox_broker_jobs_lease_shape_check;
ALTER TABLE sandbox_broker_jobs
    ADD CONSTRAINT sandbox_broker_jobs_lease_shape_check CHECK (
        (lease_owner IS NULL AND lease_token_hash IS NULL AND lease_expires_at IS NULL)
        OR
        (lease_owner IS NOT NULL AND lease_token_hash IS NOT NULL
         AND lease_token_hash ~ '^[0-9a-f]{64}$'
         AND lease_expires_at IS NOT NULL)
    );

CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_tenant_state_created_idx
    ON sandbox_broker_jobs (tenant_id, state, created_at);

CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_claim_idx
    ON sandbox_broker_jobs (state, created_at, job_id)
    WHERE state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');

-- Supports bounded global admission checks over active jobs.
CREATE INDEX IF NOT EXISTS sandbox_broker_jobs_global_state_idx
    ON sandbox_broker_jobs (state, created_at)
    WHERE state IN ('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', 'COLLECTING');


-- Round-robin tenant dispatch state. A tenant is selected by least-recently
-- served timestamp; scheduler rows are locked with SKIP LOCKED by claimers.
CREATE TABLE IF NOT EXISTS sandbox_broker_tenant_scheduler (
    tenant_id TEXT PRIMARY KEY,
    last_claimed_at TIMESTAMPTZ,
    total_claims BIGINT NOT NULL DEFAULT 0 CHECK (total_claims >= 0)
);

INSERT INTO sandbox_broker_tenant_scheduler (tenant_id)
SELECT DISTINCT tenant_id FROM sandbox_broker_jobs
ON CONFLICT (tenant_id) DO NOTHING;
