-- Atomically persist verified Worker/Provider receipt bytes and replay nonces.
-- Dedicated broker database only. NEVER apply to Grox production Neon.
-- The SECURITY DEFINER caller is the trusted Supervisor, which MUST verify both
-- Ed25519 signatures before invoking this function. SQL binds the evidence to
-- current assignment/key state but does not implement Ed25519 verification.
BEGIN;

DO $preflight$
BEGIN
    IF to_regclass('public.sandbox_broker_jobs') IS NULL
       OR to_regclass('public.sandbox_broker_worker_assignments') IS NULL
       OR to_regclass('public.sandbox_broker_receipt_keys') IS NULL
       OR to_regclass('public.sandbox_broker_receipt_nonces') IS NULL THEN
        RAISE EXCEPTION 'broker jobs, assignment history, receipt keys, and nonce tables are required';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'sandbox_broker_cleanup_owner'
          AND NOT rolcanlogin AND NOT rolsuper AND NOT rolcreatedb
          AND NOT rolcreaterole AND NOT rolbypassrls AND NOT rolreplication
    ) OR NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'sandbox_broker_receipt_owner'
          AND NOT rolcanlogin AND NOT rolsuper AND NOT rolcreatedb
          AND NOT rolcreaterole AND NOT rolbypassrls AND NOT rolreplication
    ) OR NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'sandbox_broker_supervisor'
          AND NOT rolsuper AND NOT rolcreatedb
          AND NOT rolcreaterole AND NOT rolbypassrls AND NOT rolreplication
    ) THEN
        RAISE EXCEPTION 'dedicated unprivileged broker owner and Supervisor roles are required';
    END IF;
END;
$preflight$;

-- Store a server-computed digest of the exact signed bytes. pgcrypto is used
-- only inside the database function; no digest is reconstructed from JSONB.
CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA public;
DO $digest_preflight$
BEGIN
    IF to_regprocedure('public.digest(bytea,text)') IS NULL THEN
        RAISE EXCEPTION 'pgcrypto public.digest(bytea,text) is required';
    END IF;
END;
$digest_preflight$;

CREATE TABLE public.sandbox_broker_verified_receipt_pairs (
    job_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    attempt_count INTEGER NOT NULL CHECK (attempt_count >= 1),
    worker_id TEXT NOT NULL,
    lease_revision BIGINT NOT NULL CHECK (lease_revision >= 1),
    artifact_sha256 CHAR(64) NOT NULL CHECK (artifact_sha256 ~ '^[0-9a-f]{64}$'),
    platform TEXT NOT NULL CHECK (platform = 'Discord'),
    qa_profile TEXT NOT NULL CHECK (qa_profile = 'discord-offline-v1'),
    runner_image_digest CHAR(64) NOT NULL CHECK (runner_image_digest ~ '^[0-9a-f]{64}$'),
    assigned_at TIMESTAMPTZ NOT NULL,
    lease_deadline_at TIMESTAMPTZ NOT NULL,
    worker_purpose TEXT NOT NULL DEFAULT 'worker-result'
        CHECK (worker_purpose = 'worker-result'),
    worker_issuer TEXT NOT NULL,
    worker_key_id TEXT NOT NULL,
    worker_receipt_id TEXT NOT NULL,
    worker_payload BYTEA NOT NULL CHECK (octet_length(worker_payload) BETWEEN 1 AND 16384),
    worker_signature BYTEA NOT NULL CHECK (octet_length(worker_signature) = 64),
    worker_payload_sha256 BYTEA NOT NULL CHECK (octet_length(worker_payload_sha256) = 32),
    worker_status TEXT NOT NULL CHECK (worker_status IN (
        'PASSED', 'FAILED', 'TIMED_OUT', 'UNSUPPORTED_DEPENDENCY', 'INFRA_ERROR'
    )),
    worker_checks_passed BOOLEAN NOT NULL,
    worker_health_check_passed BOOLEAN NOT NULL,
    worker_test_report_sha256 CHAR(64) NOT NULL
        CHECK (worker_test_report_sha256 ~ '^[0-9a-f]{64}$'),
    provider_purpose TEXT NOT NULL DEFAULT 'provider-cleanup'
        CHECK (provider_purpose = 'provider-cleanup'),
    provider_issuer TEXT NOT NULL,
    provider_key_id TEXT NOT NULL,
    provider_receipt_id TEXT NOT NULL,
    provider_resource_id TEXT NOT NULL,
    provider_payload BYTEA NOT NULL CHECK (octet_length(provider_payload) BETWEEN 1 AND 16384),
    provider_signature BYTEA NOT NULL CHECK (octet_length(provider_signature) = 64),
    provider_payload_sha256 BYTEA NOT NULL CHECK (octet_length(provider_payload_sha256) = 32),
    provider_isolation_status TEXT NOT NULL CHECK (provider_isolation_status = 'ISOLATED'),
    provider_isolation_attestation_sha256 CHAR(64) NOT NULL
        CHECK (provider_isolation_attestation_sha256 ~ '^[0-9a-f]{64}$'),
    provider_cleanup_status TEXT NOT NULL CHECK (provider_cleanup_status = 'DELETED'),
    provider_issued_at BIGINT NOT NULL,
    verified_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    expires_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (job_id, attempt_count, lease_revision),
    UNIQUE (worker_purpose, worker_issuer, worker_key_id, worker_receipt_id),
    UNIQUE (provider_purpose, provider_issuer, provider_key_id, provider_receipt_id),
    FOREIGN KEY (job_id, attempt_count)
        REFERENCES public.sandbox_broker_worker_assignments(job_id, attempt_count)
        ON DELETE RESTRICT,
    FOREIGN KEY (worker_purpose, worker_issuer, worker_key_id)
        REFERENCES public.sandbox_broker_receipt_keys(purpose, issuer, key_id)
        ON DELETE RESTRICT,
    FOREIGN KEY (provider_purpose, provider_issuer, provider_key_id)
        REFERENCES public.sandbox_broker_receipt_keys(purpose, issuer, key_id)
        ON DELETE RESTRICT,
    CHECK (assigned_at <= lease_deadline_at),
    CHECK (expires_at > verified_at)
);

COMMENT ON TABLE public.sandbox_broker_verified_receipt_pairs IS
    'Append-only exact signed Worker/Provider receipt bytes bound to one immutable current assignment; not proof of actual provider resource absence.';

CREATE FUNCTION public.sandbox_broker_guard_verified_receipt_pair_mutation()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog
AS $guard_verified_receipt_pair$
BEGIN
    RAISE EXCEPTION 'verified receipt evidence is append-only'
        USING ERRCODE = '55000';
END;
$guard_verified_receipt_pair$;

ALTER FUNCTION public.sandbox_broker_guard_verified_receipt_pair_mutation()
    OWNER TO sandbox_broker_receipt_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_guard_verified_receipt_pair_mutation()
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;

CREATE TRIGGER sandbox_broker_verified_receipt_pairs_immutable
BEFORE UPDATE OR DELETE ON public.sandbox_broker_verified_receipt_pairs
FOR EACH ROW
EXECUTE FUNCTION public.sandbox_broker_guard_verified_receipt_pair_mutation();

CREATE TRIGGER sandbox_broker_verified_receipt_pairs_no_truncate
BEFORE TRUNCATE ON public.sandbox_broker_verified_receipt_pairs
FOR EACH STATEMENT
EXECUTE FUNCTION public.sandbox_broker_guard_verified_receipt_pair_mutation();

ALTER TABLE public.sandbox_broker_verified_receipt_pairs
    OWNER TO sandbox_broker_receipt_owner;

CREATE FUNCTION public.sandbox_broker_persist_verified_receipt_pair(
    p_assignment JSONB,
    p_worker_payload BYTEA,
    p_worker_signature BYTEA,
    p_provider_payload BYTEA,
    p_provider_signature BYTEA,
    p_expires_at TIMESTAMPTZ
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $persist_verified_receipt_pair$
DECLARE
    assignment_row RECORD;
    current_job RECORD;
    worker_doc JSONB;
    provider_doc JSONB;
    worker_issued BIGINT;
    worker_expires BIGINT;
    provider_issued BIGINT;
    provider_expires BIGINT;
    worker_issuer TEXT;
    worker_key_id TEXT;
    worker_receipt_id TEXT;
    worker_status TEXT;
    worker_checks BOOLEAN;
    worker_health BOOLEAN;
    worker_report_sha256 TEXT;
    provider_issuer TEXT;
    provider_key_id TEXT;
    provider_receipt_id TEXT;
    provider_resource_id TEXT;
    provider_isolation_sha256 TEXT;
    locked_key_count INTEGER;
    inserted_count INTEGER;
    current_time_epoch BIGINT;
BEGIN
    IF p_assignment IS NULL OR jsonb_typeof(p_assignment) <> 'object'
       OR NOT (p_assignment ?& ARRAY[
           'job_id', 'tenant_id', 'attempt_count', 'worker_id', 'lease_revision',
           'artifact_sha256', 'platform', 'qa_profile', 'runner_image_digest',
           'assigned_at', 'lease_deadline_at'
       ])
       OR (p_assignment - ARRAY[
           'job_id', 'tenant_id', 'attempt_count', 'worker_id', 'lease_revision',
           'artifact_sha256', 'platform', 'qa_profile', 'runner_image_digest',
           'assigned_at', 'lease_deadline_at'
       ]) <> '{}'::jsonb
       OR jsonb_typeof(p_assignment->'job_id') <> 'string'
       OR jsonb_typeof(p_assignment->'tenant_id') <> 'string'
       OR jsonb_typeof(p_assignment->'attempt_count') <> 'number'
       OR jsonb_typeof(p_assignment->'worker_id') <> 'string'
       OR jsonb_typeof(p_assignment->'lease_revision') <> 'number'
       OR jsonb_typeof(p_assignment->'artifact_sha256') <> 'string'
       OR jsonb_typeof(p_assignment->'platform') <> 'string'
       OR jsonb_typeof(p_assignment->'qa_profile') <> 'string'
       OR jsonb_typeof(p_assignment->'runner_image_digest') <> 'string'
       OR jsonb_typeof(p_assignment->'assigned_at') <> 'string'
       OR jsonb_typeof(p_assignment->'lease_deadline_at') <> 'string'
       OR COALESCE(p_assignment->>'job_id', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(p_assignment->>'tenant_id', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(p_assignment->>'worker_id', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$'
       OR COALESCE(p_assignment->>'artifact_sha256', '') !~ '^[0-9a-f]{64}$'
       OR COALESCE(p_assignment->>'runner_image_digest', '') !~ '^[0-9a-f]{64}$'
       OR p_assignment->>'platform' <> 'Discord'
       OR p_assignment->>'qa_profile' <> 'discord-offline-v1'
       OR p_assignment->>'attempt_count' !~ '^[1-9][0-9]*$'
       OR p_assignment->>'lease_revision' !~ '^[1-9][0-9]*$'
       OR p_worker_payload IS NULL OR octet_length(p_worker_payload) NOT BETWEEN 1 AND 16384
       OR p_provider_payload IS NULL OR octet_length(p_provider_payload) NOT BETWEEN 1 AND 16384
       OR p_worker_signature IS NULL OR octet_length(p_worker_signature) <> 64
       OR p_provider_signature IS NULL OR octet_length(p_provider_signature) <> 64
       OR p_expires_at IS NULL
       OR p_expires_at <= clock_timestamp()
       OR p_expires_at > clock_timestamp() + INTERVAL '15 minutes' THEN
        RAISE EXCEPTION 'verified receipt persistence arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    BEGIN
        worker_doc := convert_from(p_worker_payload, 'UTF8')::JSONB;
        provider_doc := convert_from(p_provider_payload, 'UTF8')::JSONB;
    EXCEPTION WHEN OTHERS THEN
        RAISE EXCEPTION 'verified receipt payload is not valid UTF-8 JSON'
            USING ERRCODE = '22023';
    END;

    IF jsonb_typeof(worker_doc) <> 'object'
       OR jsonb_typeof(provider_doc) <> 'object'
       OR NOT (worker_doc ?& ARRAY[
           'version', 'issuer', 'key_id', 'job_id', 'tenant_id', 'attempt_count',
           'lease_revision', 'artifact_sha256', 'qa_profile', 'runner_image_digest',
           'receipt_id', 'issued_at', 'expires_at', 'status', 'checks_passed',
           'health_check_passed', 'test_report_sha256'
       ])
       OR (worker_doc - ARRAY[
           'version', 'issuer', 'key_id', 'job_id', 'tenant_id', 'attempt_count',
           'lease_revision', 'artifact_sha256', 'qa_profile', 'runner_image_digest',
           'receipt_id', 'issued_at', 'expires_at', 'status', 'checks_passed',
           'health_check_passed', 'test_report_sha256'
       ]) <> '{}'::jsonb
       OR NOT (provider_doc ?& ARRAY[
           'version', 'issuer', 'key_id', 'job_id', 'tenant_id', 'attempt_count',
           'lease_revision', 'artifact_sha256', 'qa_profile', 'runner_image_digest',
           'receipt_id', 'issued_at', 'expires_at', 'worker_id', 'resource_id',
           'isolation_status', 'isolation_attestation_sha256', 'cleanup_status'
       ])
       OR (provider_doc - ARRAY[
           'version', 'issuer', 'key_id', 'job_id', 'tenant_id', 'attempt_count',
           'lease_revision', 'artifact_sha256', 'qa_profile', 'runner_image_digest',
           'receipt_id', 'issued_at', 'expires_at', 'worker_id', 'resource_id',
           'isolation_status', 'isolation_attestation_sha256', 'cleanup_status'
       ]) <> '{}'::jsonb THEN
        RAISE EXCEPTION 'verified receipt payload fields are invalid'
            USING ERRCODE = '22023';
    END IF;

    IF worker_doc->>'version' <> '1' OR provider_doc->>'version' <> '1'
       OR worker_doc->>'job_id' <> p_assignment->>'job_id'
       OR provider_doc->>'job_id' <> p_assignment->>'job_id'
       OR worker_doc->>'tenant_id' <> p_assignment->>'tenant_id'
       OR provider_doc->>'tenant_id' <> p_assignment->>'tenant_id'
       OR worker_doc->>'attempt_count' <> p_assignment->>'attempt_count'
       OR provider_doc->>'attempt_count' <> p_assignment->>'attempt_count'
       OR worker_doc->>'lease_revision' <> p_assignment->>'lease_revision'
       OR provider_doc->>'lease_revision' <> p_assignment->>'lease_revision'
       OR worker_doc->>'artifact_sha256' <> p_assignment->>'artifact_sha256'
       OR provider_doc->>'artifact_sha256' <> p_assignment->>'artifact_sha256'
       OR worker_doc->>'qa_profile' <> p_assignment->>'qa_profile'
       OR provider_doc->>'qa_profile' <> p_assignment->>'qa_profile'
       OR worker_doc->>'runner_image_digest' <> p_assignment->>'runner_image_digest'
       OR provider_doc->>'runner_image_digest' <> p_assignment->>'runner_image_digest'
       OR worker_doc->>'issuer' <> p_assignment->>'worker_id'
       OR provider_doc->>'worker_id' <> p_assignment->>'worker_id'
       OR jsonb_typeof(worker_doc->'attempt_count') <> 'number'
       OR jsonb_typeof(provider_doc->'attempt_count') <> 'number'
       OR jsonb_typeof(worker_doc->'lease_revision') <> 'number'
       OR jsonb_typeof(provider_doc->'lease_revision') <> 'number'
       OR jsonb_typeof(worker_doc->'issued_at') <> 'number'
       OR jsonb_typeof(worker_doc->'expires_at') <> 'number'
       OR jsonb_typeof(provider_doc->'issued_at') <> 'number'
       OR jsonb_typeof(provider_doc->'expires_at') <> 'number'
       OR jsonb_typeof(worker_doc->'version') <> 'number'
       OR jsonb_typeof(provider_doc->'version') <> 'number'
       OR COALESCE(worker_doc->>'issued_at', '') !~ '^[0-9]+$'
       OR COALESCE(worker_doc->>'expires_at', '') !~ '^[0-9]+$'
       OR COALESCE(provider_doc->>'issued_at', '') !~ '^[0-9]+$'
       OR COALESCE(provider_doc->>'expires_at', '') !~ '^[0-9]+$'
       OR jsonb_typeof(worker_doc->'checks_passed') <> 'boolean'
       OR jsonb_typeof(worker_doc->'health_check_passed') <> 'boolean'
       OR worker_doc->>'status' NOT IN (
           'PASSED', 'FAILED', 'TIMED_OUT', 'UNSUPPORTED_DEPENDENCY', 'INFRA_ERROR'
       )
       OR provider_doc->>'isolation_status' <> 'ISOLATED'
       OR provider_doc->>'cleanup_status' <> 'DELETED'
       OR COALESCE(worker_doc->>'issuer', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$'
       OR COALESCE(provider_doc->>'issuer', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(worker_doc->>'key_id', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(provider_doc->>'key_id', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(worker_doc->>'receipt_id', '') !~ '^[A-Za-z0-9_-]{22,128}$'
       OR COALESCE(provider_doc->>'receipt_id', '') !~ '^[A-Za-z0-9_-]{22,128}$'
       OR COALESCE(provider_doc->>'resource_id', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(worker_doc->>'test_report_sha256', '') !~ '^[0-9a-f]{64}$'
       OR COALESCE(provider_doc->>'isolation_attestation_sha256', '') !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'verified receipt payload binding is invalid'
            USING ERRCODE = '22023';
    END IF;

    worker_issued := (worker_doc->>'issued_at')::BIGINT;
    worker_expires := (worker_doc->>'expires_at')::BIGINT;
    provider_issued := (provider_doc->>'issued_at')::BIGINT;
    provider_expires := (provider_doc->>'expires_at')::BIGINT;
    current_time_epoch := floor(extract(epoch FROM clock_timestamp()))::BIGINT;
    IF worker_issued < current_time_epoch - 360
       OR worker_issued > current_time_epoch + 60
       OR provider_issued < current_time_epoch - 360
       OR provider_issued > current_time_epoch + 60
       OR worker_expires <= current_time_epoch
       OR provider_expires <= current_time_epoch
       OR worker_expires <= worker_issued
       OR provider_expires <= provider_issued
       OR worker_expires - worker_issued > 300
       OR provider_expires - provider_issued > 300
       OR provider_issued < worker_issued
       OR provider_issued > worker_expires
       OR worker_issued < floor(extract(epoch FROM (p_assignment->>'assigned_at')::TIMESTAMPTZ))::BIGINT - 60
       OR worker_issued > floor(extract(epoch FROM (p_assignment->>'lease_deadline_at')::TIMESTAMPTZ))::BIGINT + 60
       OR provider_issued > floor(extract(epoch FROM (p_assignment->>'lease_deadline_at')::TIMESTAMPTZ))::BIGINT + 60
       OR p_expires_at <> to_timestamp(GREATEST(worker_expires, provider_expires))
       OR (worker_doc->>'status' = 'PASSED'
           AND (worker_doc->>'checks_passed' <> 'true'
                OR worker_doc->>'health_check_passed' <> 'true')) THEN
        RAISE EXCEPTION 'verified receipt time window or result claims are invalid'
            USING ERRCODE = '22023';
    END IF;

    worker_issuer := worker_doc->>'issuer';
    worker_key_id := worker_doc->>'key_id';
    worker_receipt_id := worker_doc->>'receipt_id';
    worker_status := worker_doc->>'status';
    worker_checks := (worker_doc->>'checks_passed')::BOOLEAN;
    worker_health := (worker_doc->>'health_check_passed')::BOOLEAN;
    worker_report_sha256 := worker_doc->>'test_report_sha256';
    provider_issuer := provider_doc->>'issuer';
    provider_key_id := provider_doc->>'key_id';
    provider_receipt_id := provider_doc->>'receipt_id';
    provider_resource_id := provider_doc->>'resource_id';
    provider_isolation_sha256 := provider_doc->>'isolation_attestation_sha256';

    -- Lock the current job first. This serializes against claim/reassignment
    -- and prevents a stale Python lookup from racing the evidence insert.
    SELECT job.*
    INTO current_job
    FROM public.sandbox_broker_jobs AS job
    WHERE job.job_id = p_assignment->>'job_id'
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN FALSE;
    END IF;

    IF current_job.state <> 'RUNNING'
       OR current_job.lease_expires_at <= clock_timestamp()
       OR current_job.lease_deadline_at <= clock_timestamp()
       OR current_job.attempt_count <> (p_assignment->>'attempt_count')::INTEGER
       OR current_job.assigned_attempt_count <> (p_assignment->>'attempt_count')::INTEGER
       OR current_job.assigned_worker_id <> p_assignment->>'worker_id'
       OR current_job.revision <> (p_assignment->>'lease_revision')::BIGINT
       OR current_job.tenant_id <> p_assignment->>'tenant_id'
       OR current_job.artifact_sha256 <> p_assignment->>'artifact_sha256'
       OR current_job.platform <> p_assignment->>'platform'
       OR current_job.qa_profile <> p_assignment->>'qa_profile'
       OR current_job.runner_image_digest <> p_assignment->>'runner_image_digest'
       OR current_job.worker_assigned_at <> (p_assignment->>'assigned_at')::TIMESTAMPTZ
       OR current_job.lease_deadline_at <> (p_assignment->>'lease_deadline_at')::TIMESTAMPTZ THEN
        RETURN FALSE;
    END IF;

    SELECT assignment.*
    INTO assignment_row
    FROM public.sandbox_broker_worker_assignments AS assignment
    WHERE assignment.job_id = p_assignment->>'job_id'
      AND assignment.tenant_id = p_assignment->>'tenant_id'
      AND assignment.attempt_count = (p_assignment->>'attempt_count')::INTEGER
      AND assignment.worker_id = p_assignment->>'worker_id'
      AND assignment.lease_revision = (p_assignment->>'lease_revision')::BIGINT
      AND assignment.artifact_sha256 = p_assignment->>'artifact_sha256'
      AND assignment.platform = p_assignment->>'platform'
      AND assignment.qa_profile = p_assignment->>'qa_profile'
      AND assignment.runner_image_digest = p_assignment->>'runner_image_digest'
      AND assignment.assigned_at = (p_assignment->>'assigned_at')::TIMESTAMPTZ
      AND assignment.lease_deadline_at = (p_assignment->>'lease_deadline_at')::TIMESTAMPTZ
    ;

    IF NOT FOUND THEN
        RETURN FALSE;
    END IF;

    -- Lock both active trusted keys in deterministic order. Concurrent
    -- revocation either wins first and blocks acceptance, or waits for commit.
    PERFORM key_row.purpose
    FROM public.sandbox_broker_receipt_keys AS key_row
    WHERE (
        (key_row.purpose = 'worker-result'
         AND key_row.issuer = worker_issuer AND key_row.key_id = worker_key_id)
        OR
        (key_row.purpose = 'provider-cleanup'
         AND key_row.issuer = provider_issuer AND key_row.key_id = provider_key_id)
    )
      AND key_row.revoked_at IS NULL
      AND key_row.not_before <= clock_timestamp()
      AND key_row.not_after > clock_timestamp()
    ORDER BY key_row.purpose, key_row.issuer, key_row.key_id
    FOR SHARE OF key_row;

    GET DIAGNOSTICS locked_key_count = ROW_COUNT;
    IF locked_key_count <> 2 THEN
        RETURN FALSE;
    END IF;

    -- The exception block is a subtransaction: a nonce replay or evidence
    -- uniqueness conflict rolls back both nonce inserts and the evidence row.
    BEGIN
        INSERT INTO public.sandbox_broker_receipt_nonces (
            purpose, issuer, key_id, receipt_id, expires_at
        )
        VALUES
            ('worker-result', worker_issuer, worker_key_id, worker_receipt_id, p_expires_at),
            ('provider-cleanup', provider_issuer, provider_key_id, provider_receipt_id, p_expires_at);

        GET DIAGNOSTICS inserted_count = ROW_COUNT;
        IF inserted_count <> 2 THEN
            RAISE EXCEPTION 'receipt replay conflict' USING ERRCODE = '23505';
        END IF;

        INSERT INTO public.sandbox_broker_verified_receipt_pairs (
            job_id, tenant_id, attempt_count, worker_id, lease_revision,
            artifact_sha256, platform, qa_profile, runner_image_digest,
            assigned_at, lease_deadline_at,
            worker_issuer, worker_key_id, worker_receipt_id,
            worker_payload, worker_signature, worker_payload_sha256,
            worker_status, worker_checks_passed, worker_health_check_passed,
            worker_test_report_sha256,
            provider_issuer, provider_key_id, provider_receipt_id, provider_resource_id,
            provider_payload, provider_signature, provider_payload_sha256,
            provider_isolation_status, provider_isolation_attestation_sha256,
            provider_cleanup_status, provider_issued_at, expires_at
        )
        VALUES (
            p_assignment->>'job_id',
            p_assignment->>'tenant_id',
            (p_assignment->>'attempt_count')::INTEGER,
            p_assignment->>'worker_id',
            (p_assignment->>'lease_revision')::BIGINT,
            p_assignment->>'artifact_sha256',
            p_assignment->>'platform',
            p_assignment->>'qa_profile',
            p_assignment->>'runner_image_digest',
            (p_assignment->>'assigned_at')::TIMESTAMPTZ,
            (p_assignment->>'lease_deadline_at')::TIMESTAMPTZ,
            worker_issuer, worker_key_id, worker_receipt_id,
            p_worker_payload, p_worker_signature, public.digest(p_worker_payload, 'sha256'),
            worker_status, worker_checks, worker_health, worker_report_sha256,
            provider_issuer, provider_key_id, provider_receipt_id, provider_resource_id,
            p_provider_payload, p_provider_signature, public.digest(p_provider_payload, 'sha256'),
            provider_doc->>'isolation_status', provider_isolation_sha256,
            provider_doc->>'cleanup_status', provider_issued, p_expires_at
        );
    EXCEPTION WHEN unique_violation THEN
        RETURN FALSE;
    END;

    RETURN TRUE;
END;
$persist_verified_receipt_pair$;

ALTER FUNCTION public.sandbox_broker_persist_verified_receipt_pair(
    JSONB, BYTEA, BYTEA, BYTEA, BYTEA, TIMESTAMPTZ
) OWNER TO sandbox_broker_cleanup_owner;

ALTER TABLE public.sandbox_broker_verified_receipt_pairs OWNER TO sandbox_broker_receipt_owner;

-- The cleanup owner is the only function principal allowed to inspect the
-- assignment, key registry, and evidence, and to insert nonces/evidence.
GRANT SELECT ON TABLE public.sandbox_broker_receipt_keys
    TO sandbox_broker_cleanup_owner;
-- PostgreSQL requires UPDATE privilege for SELECT ... FOR SHARE. Grant it
-- only on immutable key bytes; the append-only trigger rejects any UPDATE.
GRANT UPDATE (public_key) ON TABLE public.sandbox_broker_receipt_keys
    TO sandbox_broker_cleanup_owner;
GRANT INSERT ON TABLE public.sandbox_broker_receipt_nonces
    TO sandbox_broker_cleanup_owner;
GRANT INSERT, SELECT ON TABLE public.sandbox_broker_verified_receipt_pairs
    TO sandbox_broker_cleanup_owner;

REVOKE ALL ON TABLE public.sandbox_broker_verified_receipt_pairs
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_persist_verified_receipt_pair(
    JSONB, BYTEA, BYTEA, BYTEA, BYTEA, TIMESTAMPTZ
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_persist_verified_receipt_pair(
    JSONB, BYTEA, BYTEA, BYTEA, BYTEA, TIMESTAMPTZ
) TO sandbox_broker_supervisor;

DO $function_acl$
DECLARE
    function_oid OID;
    owner_oid OID;
    supervisor_oid OID;
    grantee RECORD;
BEGIN
    SELECT procedure.oid, procedure.proowner, supervisor.oid
    INTO function_oid, owner_oid, supervisor_oid
    FROM pg_catalog.pg_proc procedure
    JOIN pg_catalog.pg_namespace namespace ON namespace.oid = procedure.pronamespace
    JOIN pg_catalog.pg_roles supervisor ON supervisor.rolname = 'sandbox_broker_supervisor'
    WHERE namespace.nspname = 'public'
      AND procedure.proname = 'sandbox_broker_persist_verified_receipt_pair'
      AND pg_catalog.oidvectortypes(procedure.proargtypes)
          = 'jsonb, bytea, bytea, bytea, bytea, timestamp with time zone';

    IF function_oid IS NULL
       OR owner_oid <> (SELECT oid FROM pg_catalog.pg_roles WHERE rolname = 'sandbox_broker_cleanup_owner') THEN
        RAISE EXCEPTION 'verified receipt persistence function owner or signature is invalid';
    END IF;

    FOR grantee IN
        SELECT DISTINCT role.rolname
        FROM pg_catalog.pg_proc procedure
        CROSS JOIN LATERAL pg_catalog.aclexplode(
            COALESCE(procedure.proacl, pg_catalog.acldefault('f', procedure.proowner))
        ) privilege
        JOIN pg_catalog.pg_roles role ON role.oid = privilege.grantee
        WHERE procedure.oid = function_oid
          AND privilege.grantee NOT IN (owner_oid, supervisor_oid)
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.sandbox_broker_persist_verified_receipt_pair(JSONB, BYTEA, BYTEA, BYTEA, BYTEA, TIMESTAMPTZ) FROM %I CASCADE',
            grantee.rolname
        );
    END LOOP;

    EXECUTE 'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.sandbox_broker_persist_verified_receipt_pair(JSONB, BYTEA, BYTEA, BYTEA, BYTEA, TIMESTAMPTZ) FROM sandbox_broker_supervisor CASCADE';
END;
$function_acl$;

REVOKE CREATE ON SCHEMA public FROM sandbox_broker_receipt_owner;
COMMIT;

       OR COALESCE(worker_doc->>'expires_at', '') !~ '^[0-9]+
       OR worker_doc->>'status' NOT IN (
           'PASSED', 'FAILED', 'TIMED_OUT', 'UNSUPPORTED_DEPENDENCY', 'INFRA_ERROR'
       )
       OR provider_doc->>'isolation_status' <> 'ISOLATED'
       OR provider_doc->>'cleanup_status' <> 'DELETED'
       OR COALESCE(worker_doc->>'issuer', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$'
       OR COALESCE(provider_doc->>'issuer', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(worker_doc->>'key_id', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(provider_doc->>'key_id', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(worker_doc->>'receipt_id', '') !~ '^[A-Za-z0-9_-]{22,128}$'
       OR COALESCE(provider_doc->>'receipt_id', '') !~ '^[A-Za-z0-9_-]{22,128}$'
       OR COALESCE(provider_doc->>'resource_id', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(worker_doc->>'test_report_sha256', '') !~ '^[0-9a-f]{64}$'
       OR COALESCE(provider_doc->>'isolation_attestation_sha256', '') !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'verified receipt payload binding is invalid'
            USING ERRCODE = '22023';
    END IF;

    worker_issued := (worker_doc->>'issued_at')::BIGINT;
    worker_expires := (worker_doc->>'expires_at')::BIGINT;
    provider_issued := (provider_doc->>'issued_at')::BIGINT;
    provider_expires := (provider_doc->>'expires_at')::BIGINT;
    current_time_epoch := floor(extract(epoch FROM clock_timestamp()))::BIGINT;
    IF worker_issued < current_time_epoch - 360
       OR worker_issued > current_time_epoch + 60
       OR provider_issued < current_time_epoch - 360
       OR provider_issued > current_time_epoch + 60
       OR worker_expires <= current_time_epoch
       OR provider_expires <= current_time_epoch
       OR worker_expires <= worker_issued
       OR provider_expires <= provider_issued
       OR worker_expires - worker_issued > 300
       OR provider_expires - provider_issued > 300
       OR provider_issued < worker_issued
       OR provider_issued > worker_expires
       OR p_expires_at <> to_timestamp(GREATEST(worker_expires, provider_expires))
       OR (worker_doc->>'status' = 'PASSED'
           AND (worker_doc->>'checks_passed' <> 'true'
                OR worker_doc->>'health_check_passed' <> 'true')) THEN
        RAISE EXCEPTION 'verified receipt time window or result claims are invalid'
            USING ERRCODE = '22023';
    END IF;

    worker_issuer := worker_doc->>'issuer';
    worker_key_id := worker_doc->>'key_id';
    worker_receipt_id := worker_doc->>'receipt_id';
    worker_status := worker_doc->>'status';
    worker_checks := (worker_doc->>'checks_passed')::BOOLEAN;
    worker_health := (worker_doc->>'health_check_passed')::BOOLEAN;
    worker_report_sha256 := worker_doc->>'test_report_sha256';
    provider_issuer := provider_doc->>'issuer';
    provider_key_id := provider_doc->>'key_id';
    provider_receipt_id := provider_doc->>'receipt_id';
    provider_resource_id := provider_doc->>'resource_id';
    provider_isolation_sha256 := provider_doc->>'isolation_attestation_sha256';

    -- Lock the current job first. This serializes against claim/reassignment
    -- and prevents a stale Python lookup from racing the evidence insert.
    SELECT job.*
    INTO current_job
    FROM public.sandbox_broker_jobs AS job
    WHERE job.job_id = p_assignment->>'job_id'
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN FALSE;
    END IF;

    IF current_job.state <> 'RUNNING'
       OR current_job.lease_expires_at <= clock_timestamp()
       OR current_job.lease_deadline_at <= clock_timestamp()
       OR current_job.attempt_count <> (p_assignment->>'attempt_count')::INTEGER
       OR current_job.assigned_attempt_count <> (p_assignment->>'attempt_count')::INTEGER
       OR current_job.assigned_worker_id <> p_assignment->>'worker_id'
       OR current_job.revision <> (p_assignment->>'lease_revision')::BIGINT
       OR current_job.tenant_id <> p_assignment->>'tenant_id'
       OR current_job.artifact_sha256 <> p_assignment->>'artifact_sha256'
       OR current_job.platform <> p_assignment->>'platform'
       OR current_job.qa_profile <> p_assignment->>'qa_profile'
       OR current_job.runner_image_digest <> p_assignment->>'runner_image_digest'
       OR current_job.worker_assigned_at <> (p_assignment->>'assigned_at')::TIMESTAMPTZ
       OR current_job.lease_deadline_at <> (p_assignment->>'lease_deadline_at')::TIMESTAMPTZ THEN
        RETURN FALSE;
    END IF;

    SELECT assignment.*
    INTO assignment_row
    FROM public.sandbox_broker_worker_assignments AS assignment
    WHERE assignment.job_id = p_assignment->>'job_id'
      AND assignment.tenant_id = p_assignment->>'tenant_id'
      AND assignment.attempt_count = (p_assignment->>'attempt_count')::INTEGER
      AND assignment.worker_id = p_assignment->>'worker_id'
      AND assignment.lease_revision = (p_assignment->>'lease_revision')::BIGINT
      AND assignment.artifact_sha256 = p_assignment->>'artifact_sha256'
      AND assignment.platform = p_assignment->>'platform'
      AND assignment.qa_profile = p_assignment->>'qa_profile'
      AND assignment.runner_image_digest = p_assignment->>'runner_image_digest'
      AND assignment.assigned_at = (p_assignment->>'assigned_at')::TIMESTAMPTZ
      AND assignment.lease_deadline_at = (p_assignment->>'lease_deadline_at')::TIMESTAMPTZ
    ;

    IF NOT FOUND THEN
        RETURN FALSE;
    END IF;

    -- Lock both active trusted keys in deterministic order. Concurrent
    -- revocation either wins first and blocks acceptance, or waits for commit.
    PERFORM key_row.purpose
    FROM public.sandbox_broker_receipt_keys AS key_row
    WHERE (
        (key_row.purpose = 'worker-result'
         AND key_row.issuer = worker_issuer AND key_row.key_id = worker_key_id)
        OR
        (key_row.purpose = 'provider-cleanup'
         AND key_row.issuer = provider_issuer AND key_row.key_id = provider_key_id)
    )
      AND key_row.revoked_at IS NULL
      AND key_row.not_before <= clock_timestamp()
      AND key_row.not_after > clock_timestamp()
    ORDER BY key_row.purpose, key_row.issuer, key_row.key_id
    FOR SHARE OF key_row;

    GET DIAGNOSTICS locked_key_count = ROW_COUNT;
    IF locked_key_count <> 2 THEN
        RETURN FALSE;
    END IF;

    -- The exception block is a subtransaction: a nonce replay or evidence
    -- uniqueness conflict rolls back both nonce inserts and the evidence row.
    BEGIN
        INSERT INTO public.sandbox_broker_receipt_nonces (
            purpose, issuer, key_id, receipt_id, expires_at
        )
        VALUES
            ('worker-result', worker_issuer, worker_key_id, worker_receipt_id, p_expires_at),
            ('provider-cleanup', provider_issuer, provider_key_id, provider_receipt_id, p_expires_at);

        GET DIAGNOSTICS inserted_count = ROW_COUNT;
        IF inserted_count <> 2 THEN
            RAISE EXCEPTION 'receipt replay conflict' USING ERRCODE = '23505';
        END IF;

        INSERT INTO public.sandbox_broker_verified_receipt_pairs (
            job_id, tenant_id, attempt_count, worker_id, lease_revision,
            artifact_sha256, platform, qa_profile, runner_image_digest,
            assigned_at, lease_deadline_at,
            worker_issuer, worker_key_id, worker_receipt_id,
            worker_payload, worker_signature, worker_payload_sha256,
            worker_status, worker_checks_passed, worker_health_check_passed,
            worker_test_report_sha256,
            provider_issuer, provider_key_id, provider_receipt_id, provider_resource_id,
            provider_payload, provider_signature, provider_payload_sha256,
            provider_isolation_status, provider_isolation_attestation_sha256,
            provider_cleanup_status, provider_issued_at, expires_at
        )
        VALUES (
            p_assignment->>'job_id',
            p_assignment->>'tenant_id',
            (p_assignment->>'attempt_count')::INTEGER,
            p_assignment->>'worker_id',
            (p_assignment->>'lease_revision')::BIGINT,
            p_assignment->>'artifact_sha256',
            p_assignment->>'platform',
            p_assignment->>'qa_profile',
            p_assignment->>'runner_image_digest',
            (p_assignment->>'assigned_at')::TIMESTAMPTZ,
            (p_assignment->>'lease_deadline_at')::TIMESTAMPTZ,
            worker_issuer, worker_key_id, worker_receipt_id,
            p_worker_payload, p_worker_signature, public.digest(p_worker_payload, 'sha256'),
            worker_status, worker_checks, worker_health, worker_report_sha256,
            provider_issuer, provider_key_id, provider_receipt_id, provider_resource_id,
            p_provider_payload, p_provider_signature, public.digest(p_provider_payload, 'sha256'),
            provider_doc->>'isolation_status', provider_isolation_sha256,
            provider_doc->>'cleanup_status', provider_issued, p_expires_at
        );
    EXCEPTION WHEN unique_violation THEN
        RETURN FALSE;
    END;

    RETURN TRUE;
END;
$persist_verified_receipt_pair$;

ALTER FUNCTION public.sandbox_broker_persist_verified_receipt_pair(
    JSONB, BYTEA, BYTEA, BYTEA, BYTEA, TIMESTAMPTZ
) OWNER TO sandbox_broker_cleanup_owner;

ALTER TABLE public.sandbox_broker_verified_receipt_pairs OWNER TO sandbox_broker_receipt_owner;

-- The cleanup owner is the only function principal allowed to inspect the
-- assignment, key registry, and evidence, and to insert nonces/evidence.
GRANT SELECT ON TABLE public.sandbox_broker_receipt_keys
    TO sandbox_broker_cleanup_owner;
-- PostgreSQL requires UPDATE privilege for SELECT ... FOR SHARE. Grant it
-- only on immutable key bytes; the append-only trigger rejects any UPDATE.
GRANT UPDATE (public_key) ON TABLE public.sandbox_broker_receipt_keys
    TO sandbox_broker_cleanup_owner;
GRANT INSERT ON TABLE public.sandbox_broker_receipt_nonces
    TO sandbox_broker_cleanup_owner;
GRANT INSERT, SELECT ON TABLE public.sandbox_broker_verified_receipt_pairs
    TO sandbox_broker_cleanup_owner;

REVOKE ALL ON TABLE public.sandbox_broker_verified_receipt_pairs
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_persist_verified_receipt_pair(
    JSONB, BYTEA, BYTEA, BYTEA, BYTEA, TIMESTAMPTZ
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_persist_verified_receipt_pair(
    JSONB, BYTEA, BYTEA, BYTEA, BYTEA, TIMESTAMPTZ
) TO sandbox_broker_supervisor;

DO $function_acl$
DECLARE
    function_oid OID;
    owner_oid OID;
    supervisor_oid OID;
    grantee RECORD;
BEGIN
    SELECT procedure.oid, procedure.proowner, supervisor.oid
    INTO function_oid, owner_oid, supervisor_oid
    FROM pg_catalog.pg_proc procedure
    JOIN pg_catalog.pg_namespace namespace ON namespace.oid = procedure.pronamespace
    JOIN pg_catalog.pg_roles supervisor ON supervisor.rolname = 'sandbox_broker_supervisor'
    WHERE namespace.nspname = 'public'
      AND procedure.proname = 'sandbox_broker_persist_verified_receipt_pair'
      AND pg_catalog.oidvectortypes(procedure.proargtypes)
          = 'jsonb, bytea, bytea, bytea, bytea, timestamp with time zone';

    IF function_oid IS NULL
       OR owner_oid <> (SELECT oid FROM pg_catalog.pg_roles WHERE rolname = 'sandbox_broker_cleanup_owner') THEN
        RAISE EXCEPTION 'verified receipt persistence function owner or signature is invalid';
    END IF;

    FOR grantee IN
        SELECT DISTINCT role.rolname
        FROM pg_catalog.pg_proc procedure
        CROSS JOIN LATERAL pg_catalog.aclexplode(
            COALESCE(procedure.proacl, pg_catalog.acldefault('f', procedure.proowner))
        ) privilege
        JOIN pg_catalog.pg_roles role ON role.oid = privilege.grantee
        WHERE procedure.oid = function_oid
          AND privilege.grantee NOT IN (owner_oid, supervisor_oid)
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.sandbox_broker_persist_verified_receipt_pair(JSONB, BYTEA, BYTEA, BYTEA, BYTEA, TIMESTAMPTZ) FROM %I CASCADE',
            grantee.rolname
        );
    END LOOP;

    EXECUTE 'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.sandbox_broker_persist_verified_receipt_pair(JSONB, BYTEA, BYTEA, BYTEA, BYTEA, TIMESTAMPTZ) FROM sandbox_broker_supervisor CASCADE';
END;
$function_acl$;

REVOKE CREATE ON SCHEMA public FROM sandbox_broker_receipt_owner;
COMMIT;

       OR COALESCE(provider_doc->>'issued_at', '') !~ '^[0-9]+
       OR worker_doc->>'status' NOT IN (
           'PASSED', 'FAILED', 'TIMED_OUT', 'UNSUPPORTED_DEPENDENCY', 'INFRA_ERROR'
       )
       OR provider_doc->>'isolation_status' <> 'ISOLATED'
       OR provider_doc->>'cleanup_status' <> 'DELETED'
       OR COALESCE(worker_doc->>'issuer', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$'
       OR COALESCE(provider_doc->>'issuer', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(worker_doc->>'key_id', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(provider_doc->>'key_id', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(worker_doc->>'receipt_id', '') !~ '^[A-Za-z0-9_-]{22,128}$'
       OR COALESCE(provider_doc->>'receipt_id', '') !~ '^[A-Za-z0-9_-]{22,128}$'
       OR COALESCE(provider_doc->>'resource_id', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(worker_doc->>'test_report_sha256', '') !~ '^[0-9a-f]{64}$'
       OR COALESCE(provider_doc->>'isolation_attestation_sha256', '') !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'verified receipt payload binding is invalid'
            USING ERRCODE = '22023';
    END IF;

    worker_issued := (worker_doc->>'issued_at')::BIGINT;
    worker_expires := (worker_doc->>'expires_at')::BIGINT;
    provider_issued := (provider_doc->>'issued_at')::BIGINT;
    provider_expires := (provider_doc->>'expires_at')::BIGINT;
    current_time_epoch := floor(extract(epoch FROM clock_timestamp()))::BIGINT;
    IF worker_issued < current_time_epoch - 360
       OR worker_issued > current_time_epoch + 60
       OR provider_issued < current_time_epoch - 360
       OR provider_issued > current_time_epoch + 60
       OR worker_expires <= current_time_epoch
       OR provider_expires <= current_time_epoch
       OR worker_expires <= worker_issued
       OR provider_expires <= provider_issued
       OR worker_expires - worker_issued > 300
       OR provider_expires - provider_issued > 300
       OR provider_issued < worker_issued
       OR provider_issued > worker_expires
       OR p_expires_at <> to_timestamp(GREATEST(worker_expires, provider_expires))
       OR (worker_doc->>'status' = 'PASSED'
           AND (worker_doc->>'checks_passed' <> 'true'
                OR worker_doc->>'health_check_passed' <> 'true')) THEN
        RAISE EXCEPTION 'verified receipt time window or result claims are invalid'
            USING ERRCODE = '22023';
    END IF;

    worker_issuer := worker_doc->>'issuer';
    worker_key_id := worker_doc->>'key_id';
    worker_receipt_id := worker_doc->>'receipt_id';
    worker_status := worker_doc->>'status';
    worker_checks := (worker_doc->>'checks_passed')::BOOLEAN;
    worker_health := (worker_doc->>'health_check_passed')::BOOLEAN;
    worker_report_sha256 := worker_doc->>'test_report_sha256';
    provider_issuer := provider_doc->>'issuer';
    provider_key_id := provider_doc->>'key_id';
    provider_receipt_id := provider_doc->>'receipt_id';
    provider_resource_id := provider_doc->>'resource_id';
    provider_isolation_sha256 := provider_doc->>'isolation_attestation_sha256';

    -- Lock the current job first. This serializes against claim/reassignment
    -- and prevents a stale Python lookup from racing the evidence insert.
    SELECT job.*
    INTO current_job
    FROM public.sandbox_broker_jobs AS job
    WHERE job.job_id = p_assignment->>'job_id'
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN FALSE;
    END IF;

    IF current_job.state <> 'RUNNING'
       OR current_job.lease_expires_at <= clock_timestamp()
       OR current_job.lease_deadline_at <= clock_timestamp()
       OR current_job.attempt_count <> (p_assignment->>'attempt_count')::INTEGER
       OR current_job.assigned_attempt_count <> (p_assignment->>'attempt_count')::INTEGER
       OR current_job.assigned_worker_id <> p_assignment->>'worker_id'
       OR current_job.revision <> (p_assignment->>'lease_revision')::BIGINT
       OR current_job.tenant_id <> p_assignment->>'tenant_id'
       OR current_job.artifact_sha256 <> p_assignment->>'artifact_sha256'
       OR current_job.platform <> p_assignment->>'platform'
       OR current_job.qa_profile <> p_assignment->>'qa_profile'
       OR current_job.runner_image_digest <> p_assignment->>'runner_image_digest'
       OR current_job.worker_assigned_at <> (p_assignment->>'assigned_at')::TIMESTAMPTZ
       OR current_job.lease_deadline_at <> (p_assignment->>'lease_deadline_at')::TIMESTAMPTZ THEN
        RETURN FALSE;
    END IF;

    SELECT assignment.*
    INTO assignment_row
    FROM public.sandbox_broker_worker_assignments AS assignment
    WHERE assignment.job_id = p_assignment->>'job_id'
      AND assignment.tenant_id = p_assignment->>'tenant_id'
      AND assignment.attempt_count = (p_assignment->>'attempt_count')::INTEGER
      AND assignment.worker_id = p_assignment->>'worker_id'
      AND assignment.lease_revision = (p_assignment->>'lease_revision')::BIGINT
      AND assignment.artifact_sha256 = p_assignment->>'artifact_sha256'
      AND assignment.platform = p_assignment->>'platform'
      AND assignment.qa_profile = p_assignment->>'qa_profile'
      AND assignment.runner_image_digest = p_assignment->>'runner_image_digest'
      AND assignment.assigned_at = (p_assignment->>'assigned_at')::TIMESTAMPTZ
      AND assignment.lease_deadline_at = (p_assignment->>'lease_deadline_at')::TIMESTAMPTZ
    ;

    IF NOT FOUND THEN
        RETURN FALSE;
    END IF;

    -- Lock both active trusted keys in deterministic order. Concurrent
    -- revocation either wins first and blocks acceptance, or waits for commit.
    PERFORM key_row.purpose
    FROM public.sandbox_broker_receipt_keys AS key_row
    WHERE (
        (key_row.purpose = 'worker-result'
         AND key_row.issuer = worker_issuer AND key_row.key_id = worker_key_id)
        OR
        (key_row.purpose = 'provider-cleanup'
         AND key_row.issuer = provider_issuer AND key_row.key_id = provider_key_id)
    )
      AND key_row.revoked_at IS NULL
      AND key_row.not_before <= clock_timestamp()
      AND key_row.not_after > clock_timestamp()
    ORDER BY key_row.purpose, key_row.issuer, key_row.key_id
    FOR SHARE OF key_row;

    GET DIAGNOSTICS locked_key_count = ROW_COUNT;
    IF locked_key_count <> 2 THEN
        RETURN FALSE;
    END IF;

    -- The exception block is a subtransaction: a nonce replay or evidence
    -- uniqueness conflict rolls back both nonce inserts and the evidence row.
    BEGIN
        INSERT INTO public.sandbox_broker_receipt_nonces (
            purpose, issuer, key_id, receipt_id, expires_at
        )
        VALUES
            ('worker-result', worker_issuer, worker_key_id, worker_receipt_id, p_expires_at),
            ('provider-cleanup', provider_issuer, provider_key_id, provider_receipt_id, p_expires_at);

        GET DIAGNOSTICS inserted_count = ROW_COUNT;
        IF inserted_count <> 2 THEN
            RAISE EXCEPTION 'receipt replay conflict' USING ERRCODE = '23505';
        END IF;

        INSERT INTO public.sandbox_broker_verified_receipt_pairs (
            job_id, tenant_id, attempt_count, worker_id, lease_revision,
            artifact_sha256, platform, qa_profile, runner_image_digest,
            assigned_at, lease_deadline_at,
            worker_issuer, worker_key_id, worker_receipt_id,
            worker_payload, worker_signature, worker_payload_sha256,
            worker_status, worker_checks_passed, worker_health_check_passed,
            worker_test_report_sha256,
            provider_issuer, provider_key_id, provider_receipt_id, provider_resource_id,
            provider_payload, provider_signature, provider_payload_sha256,
            provider_isolation_status, provider_isolation_attestation_sha256,
            provider_cleanup_status, provider_issued_at, expires_at
        )
        VALUES (
            p_assignment->>'job_id',
            p_assignment->>'tenant_id',
            (p_assignment->>'attempt_count')::INTEGER,
            p_assignment->>'worker_id',
            (p_assignment->>'lease_revision')::BIGINT,
            p_assignment->>'artifact_sha256',
            p_assignment->>'platform',
            p_assignment->>'qa_profile',
            p_assignment->>'runner_image_digest',
            (p_assignment->>'assigned_at')::TIMESTAMPTZ,
            (p_assignment->>'lease_deadline_at')::TIMESTAMPTZ,
            worker_issuer, worker_key_id, worker_receipt_id,
            p_worker_payload, p_worker_signature, public.digest(p_worker_payload, 'sha256'),
            worker_status, worker_checks, worker_health, worker_report_sha256,
            provider_issuer, provider_key_id, provider_receipt_id, provider_resource_id,
            p_provider_payload, p_provider_signature, public.digest(p_provider_payload, 'sha256'),
            provider_doc->>'isolation_status', provider_isolation_sha256,
            provider_doc->>'cleanup_status', provider_issued, p_expires_at
        );
    EXCEPTION WHEN unique_violation THEN
        RETURN FALSE;
    END;

    RETURN TRUE;
END;
$persist_verified_receipt_pair$;

ALTER FUNCTION public.sandbox_broker_persist_verified_receipt_pair(
    JSONB, BYTEA, BYTEA, BYTEA, BYTEA, TIMESTAMPTZ
) OWNER TO sandbox_broker_cleanup_owner;

ALTER TABLE public.sandbox_broker_verified_receipt_pairs OWNER TO sandbox_broker_receipt_owner;

-- The cleanup owner is the only function principal allowed to inspect the
-- assignment, key registry, and evidence, and to insert nonces/evidence.
GRANT SELECT ON TABLE public.sandbox_broker_receipt_keys
    TO sandbox_broker_cleanup_owner;
-- PostgreSQL requires UPDATE privilege for SELECT ... FOR SHARE. Grant it
-- only on immutable key bytes; the append-only trigger rejects any UPDATE.
GRANT UPDATE (public_key) ON TABLE public.sandbox_broker_receipt_keys
    TO sandbox_broker_cleanup_owner;
GRANT INSERT ON TABLE public.sandbox_broker_receipt_nonces
    TO sandbox_broker_cleanup_owner;
GRANT INSERT, SELECT ON TABLE public.sandbox_broker_verified_receipt_pairs
    TO sandbox_broker_cleanup_owner;

REVOKE ALL ON TABLE public.sandbox_broker_verified_receipt_pairs
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_persist_verified_receipt_pair(
    JSONB, BYTEA, BYTEA, BYTEA, BYTEA, TIMESTAMPTZ
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_persist_verified_receipt_pair(
    JSONB, BYTEA, BYTEA, BYTEA, BYTEA, TIMESTAMPTZ
) TO sandbox_broker_supervisor;

DO $function_acl$
DECLARE
    function_oid OID;
    owner_oid OID;
    supervisor_oid OID;
    grantee RECORD;
BEGIN
    SELECT procedure.oid, procedure.proowner, supervisor.oid
    INTO function_oid, owner_oid, supervisor_oid
    FROM pg_catalog.pg_proc procedure
    JOIN pg_catalog.pg_namespace namespace ON namespace.oid = procedure.pronamespace
    JOIN pg_catalog.pg_roles supervisor ON supervisor.rolname = 'sandbox_broker_supervisor'
    WHERE namespace.nspname = 'public'
      AND procedure.proname = 'sandbox_broker_persist_verified_receipt_pair'
      AND pg_catalog.oidvectortypes(procedure.proargtypes)
          = 'jsonb, bytea, bytea, bytea, bytea, timestamp with time zone';

    IF function_oid IS NULL
       OR owner_oid <> (SELECT oid FROM pg_catalog.pg_roles WHERE rolname = 'sandbox_broker_cleanup_owner') THEN
        RAISE EXCEPTION 'verified receipt persistence function owner or signature is invalid';
    END IF;

    FOR grantee IN
        SELECT DISTINCT role.rolname
        FROM pg_catalog.pg_proc procedure
        CROSS JOIN LATERAL pg_catalog.aclexplode(
            COALESCE(procedure.proacl, pg_catalog.acldefault('f', procedure.proowner))
        ) privilege
        JOIN pg_catalog.pg_roles role ON role.oid = privilege.grantee
        WHERE procedure.oid = function_oid
          AND privilege.grantee NOT IN (owner_oid, supervisor_oid)
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.sandbox_broker_persist_verified_receipt_pair(JSONB, BYTEA, BYTEA, BYTEA, BYTEA, TIMESTAMPTZ) FROM %I CASCADE',
            grantee.rolname
        );
    END LOOP;

    EXECUTE 'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.sandbox_broker_persist_verified_receipt_pair(JSONB, BYTEA, BYTEA, BYTEA, BYTEA, TIMESTAMPTZ) FROM sandbox_broker_supervisor CASCADE';
END;
$function_acl$;

REVOKE CREATE ON SCHEMA public FROM sandbox_broker_receipt_owner;
COMMIT;

       OR COALESCE(provider_doc->>'expires_at', '') !~ '^[0-9]+
       OR worker_doc->>'status' NOT IN (
           'PASSED', 'FAILED', 'TIMED_OUT', 'UNSUPPORTED_DEPENDENCY', 'INFRA_ERROR'
       )
       OR provider_doc->>'isolation_status' <> 'ISOLATED'
       OR provider_doc->>'cleanup_status' <> 'DELETED'
       OR COALESCE(worker_doc->>'issuer', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$'
       OR COALESCE(provider_doc->>'issuer', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(worker_doc->>'key_id', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(provider_doc->>'key_id', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(worker_doc->>'receipt_id', '') !~ '^[A-Za-z0-9_-]{22,128}$'
       OR COALESCE(provider_doc->>'receipt_id', '') !~ '^[A-Za-z0-9_-]{22,128}$'
       OR COALESCE(provider_doc->>'resource_id', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(worker_doc->>'test_report_sha256', '') !~ '^[0-9a-f]{64}$'
       OR COALESCE(provider_doc->>'isolation_attestation_sha256', '') !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'verified receipt payload binding is invalid'
            USING ERRCODE = '22023';
    END IF;

    worker_issued := (worker_doc->>'issued_at')::BIGINT;
    worker_expires := (worker_doc->>'expires_at')::BIGINT;
    provider_issued := (provider_doc->>'issued_at')::BIGINT;
    provider_expires := (provider_doc->>'expires_at')::BIGINT;
    current_time_epoch := floor(extract(epoch FROM clock_timestamp()))::BIGINT;
    IF worker_issued < current_time_epoch - 360
       OR worker_issued > current_time_epoch + 60
       OR provider_issued < current_time_epoch - 360
       OR provider_issued > current_time_epoch + 60
       OR worker_expires <= current_time_epoch
       OR provider_expires <= current_time_epoch
       OR worker_expires <= worker_issued
       OR provider_expires <= provider_issued
       OR worker_expires - worker_issued > 300
       OR provider_expires - provider_issued > 300
       OR provider_issued < worker_issued
       OR provider_issued > worker_expires
       OR p_expires_at <> to_timestamp(GREATEST(worker_expires, provider_expires))
       OR (worker_doc->>'status' = 'PASSED'
           AND (worker_doc->>'checks_passed' <> 'true'
                OR worker_doc->>'health_check_passed' <> 'true')) THEN
        RAISE EXCEPTION 'verified receipt time window or result claims are invalid'
            USING ERRCODE = '22023';
    END IF;

    worker_issuer := worker_doc->>'issuer';
    worker_key_id := worker_doc->>'key_id';
    worker_receipt_id := worker_doc->>'receipt_id';
    worker_status := worker_doc->>'status';
    worker_checks := (worker_doc->>'checks_passed')::BOOLEAN;
    worker_health := (worker_doc->>'health_check_passed')::BOOLEAN;
    worker_report_sha256 := worker_doc->>'test_report_sha256';
    provider_issuer := provider_doc->>'issuer';
    provider_key_id := provider_doc->>'key_id';
    provider_receipt_id := provider_doc->>'receipt_id';
    provider_resource_id := provider_doc->>'resource_id';
    provider_isolation_sha256 := provider_doc->>'isolation_attestation_sha256';

    -- Lock the current job first. This serializes against claim/reassignment
    -- and prevents a stale Python lookup from racing the evidence insert.
    SELECT job.*
    INTO current_job
    FROM public.sandbox_broker_jobs AS job
    WHERE job.job_id = p_assignment->>'job_id'
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN FALSE;
    END IF;

    IF current_job.state <> 'RUNNING'
       OR current_job.lease_expires_at <= clock_timestamp()
       OR current_job.lease_deadline_at <= clock_timestamp()
       OR current_job.attempt_count <> (p_assignment->>'attempt_count')::INTEGER
       OR current_job.assigned_attempt_count <> (p_assignment->>'attempt_count')::INTEGER
       OR current_job.assigned_worker_id <> p_assignment->>'worker_id'
       OR current_job.revision <> (p_assignment->>'lease_revision')::BIGINT
       OR current_job.tenant_id <> p_assignment->>'tenant_id'
       OR current_job.artifact_sha256 <> p_assignment->>'artifact_sha256'
       OR current_job.platform <> p_assignment->>'platform'
       OR current_job.qa_profile <> p_assignment->>'qa_profile'
       OR current_job.runner_image_digest <> p_assignment->>'runner_image_digest'
       OR current_job.worker_assigned_at <> (p_assignment->>'assigned_at')::TIMESTAMPTZ
       OR current_job.lease_deadline_at <> (p_assignment->>'lease_deadline_at')::TIMESTAMPTZ THEN
        RETURN FALSE;
    END IF;

    SELECT assignment.*
    INTO assignment_row
    FROM public.sandbox_broker_worker_assignments AS assignment
    WHERE assignment.job_id = p_assignment->>'job_id'
      AND assignment.tenant_id = p_assignment->>'tenant_id'
      AND assignment.attempt_count = (p_assignment->>'attempt_count')::INTEGER
      AND assignment.worker_id = p_assignment->>'worker_id'
      AND assignment.lease_revision = (p_assignment->>'lease_revision')::BIGINT
      AND assignment.artifact_sha256 = p_assignment->>'artifact_sha256'
      AND assignment.platform = p_assignment->>'platform'
      AND assignment.qa_profile = p_assignment->>'qa_profile'
      AND assignment.runner_image_digest = p_assignment->>'runner_image_digest'
      AND assignment.assigned_at = (p_assignment->>'assigned_at')::TIMESTAMPTZ
      AND assignment.lease_deadline_at = (p_assignment->>'lease_deadline_at')::TIMESTAMPTZ
    ;

    IF NOT FOUND THEN
        RETURN FALSE;
    END IF;

    -- Lock both active trusted keys in deterministic order. Concurrent
    -- revocation either wins first and blocks acceptance, or waits for commit.
    PERFORM key_row.purpose
    FROM public.sandbox_broker_receipt_keys AS key_row
    WHERE (
        (key_row.purpose = 'worker-result'
         AND key_row.issuer = worker_issuer AND key_row.key_id = worker_key_id)
        OR
        (key_row.purpose = 'provider-cleanup'
         AND key_row.issuer = provider_issuer AND key_row.key_id = provider_key_id)
    )
      AND key_row.revoked_at IS NULL
      AND key_row.not_before <= clock_timestamp()
      AND key_row.not_after > clock_timestamp()
    ORDER BY key_row.purpose, key_row.issuer, key_row.key_id
    FOR SHARE OF key_row;

    GET DIAGNOSTICS locked_key_count = ROW_COUNT;
    IF locked_key_count <> 2 THEN
        RETURN FALSE;
    END IF;

    -- The exception block is a subtransaction: a nonce replay or evidence
    -- uniqueness conflict rolls back both nonce inserts and the evidence row.
    BEGIN
        INSERT INTO public.sandbox_broker_receipt_nonces (
            purpose, issuer, key_id, receipt_id, expires_at
        )
        VALUES
            ('worker-result', worker_issuer, worker_key_id, worker_receipt_id, p_expires_at),
            ('provider-cleanup', provider_issuer, provider_key_id, provider_receipt_id, p_expires_at);

        GET DIAGNOSTICS inserted_count = ROW_COUNT;
        IF inserted_count <> 2 THEN
            RAISE EXCEPTION 'receipt replay conflict' USING ERRCODE = '23505';
        END IF;

        INSERT INTO public.sandbox_broker_verified_receipt_pairs (
            job_id, tenant_id, attempt_count, worker_id, lease_revision,
            artifact_sha256, platform, qa_profile, runner_image_digest,
            assigned_at, lease_deadline_at,
            worker_issuer, worker_key_id, worker_receipt_id,
            worker_payload, worker_signature, worker_payload_sha256,
            worker_status, worker_checks_passed, worker_health_check_passed,
            worker_test_report_sha256,
            provider_issuer, provider_key_id, provider_receipt_id, provider_resource_id,
            provider_payload, provider_signature, provider_payload_sha256,
            provider_isolation_status, provider_isolation_attestation_sha256,
            provider_cleanup_status, provider_issued_at, expires_at
        )
        VALUES (
            p_assignment->>'job_id',
            p_assignment->>'tenant_id',
            (p_assignment->>'attempt_count')::INTEGER,
            p_assignment->>'worker_id',
            (p_assignment->>'lease_revision')::BIGINT,
            p_assignment->>'artifact_sha256',
            p_assignment->>'platform',
            p_assignment->>'qa_profile',
            p_assignment->>'runner_image_digest',
            (p_assignment->>'assigned_at')::TIMESTAMPTZ,
            (p_assignment->>'lease_deadline_at')::TIMESTAMPTZ,
            worker_issuer, worker_key_id, worker_receipt_id,
            p_worker_payload, p_worker_signature, public.digest(p_worker_payload, 'sha256'),
            worker_status, worker_checks, worker_health, worker_report_sha256,
            provider_issuer, provider_key_id, provider_receipt_id, provider_resource_id,
            p_provider_payload, p_provider_signature, public.digest(p_provider_payload, 'sha256'),
            provider_doc->>'isolation_status', provider_isolation_sha256,
            provider_doc->>'cleanup_status', provider_issued, p_expires_at
        );
    EXCEPTION WHEN unique_violation THEN
        RETURN FALSE;
    END;

    RETURN TRUE;
END;
$persist_verified_receipt_pair$;

ALTER FUNCTION public.sandbox_broker_persist_verified_receipt_pair(
    JSONB, BYTEA, BYTEA, BYTEA, BYTEA, TIMESTAMPTZ
) OWNER TO sandbox_broker_cleanup_owner;

ALTER TABLE public.sandbox_broker_verified_receipt_pairs OWNER TO sandbox_broker_receipt_owner;

-- The cleanup owner is the only function principal allowed to inspect the
-- assignment, key registry, and evidence, and to insert nonces/evidence.
GRANT SELECT ON TABLE public.sandbox_broker_receipt_keys
    TO sandbox_broker_cleanup_owner;
-- PostgreSQL requires UPDATE privilege for SELECT ... FOR SHARE. Grant it
-- only on immutable key bytes; the append-only trigger rejects any UPDATE.
GRANT UPDATE (public_key) ON TABLE public.sandbox_broker_receipt_keys
    TO sandbox_broker_cleanup_owner;
GRANT INSERT ON TABLE public.sandbox_broker_receipt_nonces
    TO sandbox_broker_cleanup_owner;
GRANT INSERT, SELECT ON TABLE public.sandbox_broker_verified_receipt_pairs
    TO sandbox_broker_cleanup_owner;

REVOKE ALL ON TABLE public.sandbox_broker_verified_receipt_pairs
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_persist_verified_receipt_pair(
    JSONB, BYTEA, BYTEA, BYTEA, BYTEA, TIMESTAMPTZ
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_persist_verified_receipt_pair(
    JSONB, BYTEA, BYTEA, BYTEA, BYTEA, TIMESTAMPTZ
) TO sandbox_broker_supervisor;

DO $function_acl$
DECLARE
    function_oid OID;
    owner_oid OID;
    supervisor_oid OID;
    grantee RECORD;
BEGIN
    SELECT procedure.oid, procedure.proowner, supervisor.oid
    INTO function_oid, owner_oid, supervisor_oid
    FROM pg_catalog.pg_proc procedure
    JOIN pg_catalog.pg_namespace namespace ON namespace.oid = procedure.pronamespace
    JOIN pg_catalog.pg_roles supervisor ON supervisor.rolname = 'sandbox_broker_supervisor'
    WHERE namespace.nspname = 'public'
      AND procedure.proname = 'sandbox_broker_persist_verified_receipt_pair'
      AND pg_catalog.oidvectortypes(procedure.proargtypes)
          = 'jsonb, bytea, bytea, bytea, bytea, timestamp with time zone';

    IF function_oid IS NULL
       OR owner_oid <> (SELECT oid FROM pg_catalog.pg_roles WHERE rolname = 'sandbox_broker_cleanup_owner') THEN
        RAISE EXCEPTION 'verified receipt persistence function owner or signature is invalid';
    END IF;

    FOR grantee IN
        SELECT DISTINCT role.rolname
        FROM pg_catalog.pg_proc procedure
        CROSS JOIN LATERAL pg_catalog.aclexplode(
            COALESCE(procedure.proacl, pg_catalog.acldefault('f', procedure.proowner))
        ) privilege
        JOIN pg_catalog.pg_roles role ON role.oid = privilege.grantee
        WHERE procedure.oid = function_oid
          AND privilege.grantee NOT IN (owner_oid, supervisor_oid)
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.sandbox_broker_persist_verified_receipt_pair(JSONB, BYTEA, BYTEA, BYTEA, BYTEA, TIMESTAMPTZ) FROM %I CASCADE',
            grantee.rolname
        );
    END LOOP;

    EXECUTE 'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.sandbox_broker_persist_verified_receipt_pair(JSONB, BYTEA, BYTEA, BYTEA, BYTEA, TIMESTAMPTZ) FROM sandbox_broker_supervisor CASCADE';
END;
$function_acl$;

REVOKE CREATE ON SCHEMA public FROM sandbox_broker_receipt_owner;
COMMIT;

       OR jsonb_typeof(worker_doc->'checks_passed') <> 'boolean'
       OR jsonb_typeof(worker_doc->'health_check_passed') <> 'boolean'
       OR worker_doc->>'status' NOT IN (
           'PASSED', 'FAILED', 'TIMED_OUT', 'UNSUPPORTED_DEPENDENCY', 'INFRA_ERROR'
       )
       OR provider_doc->>'isolation_status' <> 'ISOLATED'
       OR provider_doc->>'cleanup_status' <> 'DELETED'
       OR COALESCE(worker_doc->>'issuer', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$'
       OR COALESCE(provider_doc->>'issuer', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(worker_doc->>'key_id', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(provider_doc->>'key_id', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(worker_doc->>'receipt_id', '') !~ '^[A-Za-z0-9_-]{22,128}$'
       OR COALESCE(provider_doc->>'receipt_id', '') !~ '^[A-Za-z0-9_-]{22,128}$'
       OR COALESCE(provider_doc->>'resource_id', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(worker_doc->>'test_report_sha256', '') !~ '^[0-9a-f]{64}$'
       OR COALESCE(provider_doc->>'isolation_attestation_sha256', '') !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'verified receipt payload binding is invalid'
            USING ERRCODE = '22023';
    END IF;

    worker_issued := (worker_doc->>'issued_at')::BIGINT;
    worker_expires := (worker_doc->>'expires_at')::BIGINT;
    provider_issued := (provider_doc->>'issued_at')::BIGINT;
    provider_expires := (provider_doc->>'expires_at')::BIGINT;
    current_time_epoch := floor(extract(epoch FROM clock_timestamp()))::BIGINT;
    IF worker_issued < current_time_epoch - 360
       OR worker_issued > current_time_epoch + 60
       OR provider_issued < current_time_epoch - 360
       OR provider_issued > current_time_epoch + 60
       OR worker_expires <= current_time_epoch
       OR provider_expires <= current_time_epoch
       OR worker_expires <= worker_issued
       OR provider_expires <= provider_issued
       OR worker_expires - worker_issued > 300
       OR provider_expires - provider_issued > 300
       OR provider_issued < worker_issued
       OR provider_issued > worker_expires
       OR p_expires_at <> to_timestamp(GREATEST(worker_expires, provider_expires))
       OR (worker_doc->>'status' = 'PASSED'
           AND (worker_doc->>'checks_passed' <> 'true'
                OR worker_doc->>'health_check_passed' <> 'true')) THEN
        RAISE EXCEPTION 'verified receipt time window or result claims are invalid'
            USING ERRCODE = '22023';
    END IF;

    worker_issuer := worker_doc->>'issuer';
    worker_key_id := worker_doc->>'key_id';
    worker_receipt_id := worker_doc->>'receipt_id';
    worker_status := worker_doc->>'status';
    worker_checks := (worker_doc->>'checks_passed')::BOOLEAN;
    worker_health := (worker_doc->>'health_check_passed')::BOOLEAN;
    worker_report_sha256 := worker_doc->>'test_report_sha256';
    provider_issuer := provider_doc->>'issuer';
    provider_key_id := provider_doc->>'key_id';
    provider_receipt_id := provider_doc->>'receipt_id';
    provider_resource_id := provider_doc->>'resource_id';
    provider_isolation_sha256 := provider_doc->>'isolation_attestation_sha256';

    -- Lock the current job first. This serializes against claim/reassignment
    -- and prevents a stale Python lookup from racing the evidence insert.
    SELECT job.*
    INTO current_job
    FROM public.sandbox_broker_jobs AS job
    WHERE job.job_id = p_assignment->>'job_id'
    FOR UPDATE;

    IF NOT FOUND THEN
        RETURN FALSE;
    END IF;

    IF current_job.state <> 'RUNNING'
       OR current_job.lease_expires_at <= clock_timestamp()
       OR current_job.lease_deadline_at <= clock_timestamp()
       OR current_job.attempt_count <> (p_assignment->>'attempt_count')::INTEGER
       OR current_job.assigned_attempt_count <> (p_assignment->>'attempt_count')::INTEGER
       OR current_job.assigned_worker_id <> p_assignment->>'worker_id'
       OR current_job.revision <> (p_assignment->>'lease_revision')::BIGINT
       OR current_job.tenant_id <> p_assignment->>'tenant_id'
       OR current_job.artifact_sha256 <> p_assignment->>'artifact_sha256'
       OR current_job.platform <> p_assignment->>'platform'
       OR current_job.qa_profile <> p_assignment->>'qa_profile'
       OR current_job.runner_image_digest <> p_assignment->>'runner_image_digest'
       OR current_job.worker_assigned_at <> (p_assignment->>'assigned_at')::TIMESTAMPTZ
       OR current_job.lease_deadline_at <> (p_assignment->>'lease_deadline_at')::TIMESTAMPTZ THEN
        RETURN FALSE;
    END IF;

    SELECT assignment.*
    INTO assignment_row
    FROM public.sandbox_broker_worker_assignments AS assignment
    WHERE assignment.job_id = p_assignment->>'job_id'
      AND assignment.tenant_id = p_assignment->>'tenant_id'
      AND assignment.attempt_count = (p_assignment->>'attempt_count')::INTEGER
      AND assignment.worker_id = p_assignment->>'worker_id'
      AND assignment.lease_revision = (p_assignment->>'lease_revision')::BIGINT
      AND assignment.artifact_sha256 = p_assignment->>'artifact_sha256'
      AND assignment.platform = p_assignment->>'platform'
      AND assignment.qa_profile = p_assignment->>'qa_profile'
      AND assignment.runner_image_digest = p_assignment->>'runner_image_digest'
      AND assignment.assigned_at = (p_assignment->>'assigned_at')::TIMESTAMPTZ
      AND assignment.lease_deadline_at = (p_assignment->>'lease_deadline_at')::TIMESTAMPTZ
    ;

    IF NOT FOUND THEN
        RETURN FALSE;
    END IF;

    -- Lock both active trusted keys in deterministic order. Concurrent
    -- revocation either wins first and blocks acceptance, or waits for commit.
    PERFORM key_row.purpose
    FROM public.sandbox_broker_receipt_keys AS key_row
    WHERE (
        (key_row.purpose = 'worker-result'
         AND key_row.issuer = worker_issuer AND key_row.key_id = worker_key_id)
        OR
        (key_row.purpose = 'provider-cleanup'
         AND key_row.issuer = provider_issuer AND key_row.key_id = provider_key_id)
    )
      AND key_row.revoked_at IS NULL
      AND key_row.not_before <= clock_timestamp()
      AND key_row.not_after > clock_timestamp()
    ORDER BY key_row.purpose, key_row.issuer, key_row.key_id
    FOR SHARE OF key_row;

    GET DIAGNOSTICS locked_key_count = ROW_COUNT;
    IF locked_key_count <> 2 THEN
        RETURN FALSE;
    END IF;

    -- The exception block is a subtransaction: a nonce replay or evidence
    -- uniqueness conflict rolls back both nonce inserts and the evidence row.
    BEGIN
        INSERT INTO public.sandbox_broker_receipt_nonces (
            purpose, issuer, key_id, receipt_id, expires_at
        )
        VALUES
            ('worker-result', worker_issuer, worker_key_id, worker_receipt_id, p_expires_at),
            ('provider-cleanup', provider_issuer, provider_key_id, provider_receipt_id, p_expires_at);

        GET DIAGNOSTICS inserted_count = ROW_COUNT;
        IF inserted_count <> 2 THEN
            RAISE EXCEPTION 'receipt replay conflict' USING ERRCODE = '23505';
        END IF;

        INSERT INTO public.sandbox_broker_verified_receipt_pairs (
            job_id, tenant_id, attempt_count, worker_id, lease_revision,
            artifact_sha256, platform, qa_profile, runner_image_digest,
            assigned_at, lease_deadline_at,
            worker_issuer, worker_key_id, worker_receipt_id,
            worker_payload, worker_signature, worker_payload_sha256,
            worker_status, worker_checks_passed, worker_health_check_passed,
            worker_test_report_sha256,
            provider_issuer, provider_key_id, provider_receipt_id, provider_resource_id,
            provider_payload, provider_signature, provider_payload_sha256,
            provider_isolation_status, provider_isolation_attestation_sha256,
            provider_cleanup_status, provider_issued_at, expires_at
        )
        VALUES (
            p_assignment->>'job_id',
            p_assignment->>'tenant_id',
            (p_assignment->>'attempt_count')::INTEGER,
            p_assignment->>'worker_id',
            (p_assignment->>'lease_revision')::BIGINT,
            p_assignment->>'artifact_sha256',
            p_assignment->>'platform',
            p_assignment->>'qa_profile',
            p_assignment->>'runner_image_digest',
            (p_assignment->>'assigned_at')::TIMESTAMPTZ,
            (p_assignment->>'lease_deadline_at')::TIMESTAMPTZ,
            worker_issuer, worker_key_id, worker_receipt_id,
            p_worker_payload, p_worker_signature, public.digest(p_worker_payload, 'sha256'),
            worker_status, worker_checks, worker_health, worker_report_sha256,
            provider_issuer, provider_key_id, provider_receipt_id, provider_resource_id,
            p_provider_payload, p_provider_signature, public.digest(p_provider_payload, 'sha256'),
            provider_doc->>'isolation_status', provider_isolation_sha256,
            provider_doc->>'cleanup_status', provider_issued, p_expires_at
        );
    EXCEPTION WHEN unique_violation THEN
        RETURN FALSE;
    END;

    RETURN TRUE;
END;
$persist_verified_receipt_pair$;

ALTER FUNCTION public.sandbox_broker_persist_verified_receipt_pair(
    JSONB, BYTEA, BYTEA, BYTEA, BYTEA, TIMESTAMPTZ
) OWNER TO sandbox_broker_cleanup_owner;

ALTER TABLE public.sandbox_broker_verified_receipt_pairs OWNER TO sandbox_broker_receipt_owner;

-- The cleanup owner is the only function principal allowed to inspect the
-- assignment, key registry, and evidence, and to insert nonces/evidence.
GRANT SELECT ON TABLE public.sandbox_broker_receipt_keys
    TO sandbox_broker_cleanup_owner;
-- PostgreSQL requires UPDATE privilege for SELECT ... FOR SHARE. Grant it
-- only on immutable key bytes; the append-only trigger rejects any UPDATE.
GRANT UPDATE (public_key) ON TABLE public.sandbox_broker_receipt_keys
    TO sandbox_broker_cleanup_owner;
GRANT INSERT ON TABLE public.sandbox_broker_receipt_nonces
    TO sandbox_broker_cleanup_owner;
GRANT INSERT, SELECT ON TABLE public.sandbox_broker_verified_receipt_pairs
    TO sandbox_broker_cleanup_owner;

REVOKE ALL ON TABLE public.sandbox_broker_verified_receipt_pairs
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_persist_verified_receipt_pair(
    JSONB, BYTEA, BYTEA, BYTEA, BYTEA, TIMESTAMPTZ
) FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_persist_verified_receipt_pair(
    JSONB, BYTEA, BYTEA, BYTEA, BYTEA, TIMESTAMPTZ
) TO sandbox_broker_supervisor;

DO $function_acl$
DECLARE
    function_oid OID;
    owner_oid OID;
    supervisor_oid OID;
    grantee RECORD;
BEGIN
    SELECT procedure.oid, procedure.proowner, supervisor.oid
    INTO function_oid, owner_oid, supervisor_oid
    FROM pg_catalog.pg_proc procedure
    JOIN pg_catalog.pg_namespace namespace ON namespace.oid = procedure.pronamespace
    JOIN pg_catalog.pg_roles supervisor ON supervisor.rolname = 'sandbox_broker_supervisor'
    WHERE namespace.nspname = 'public'
      AND procedure.proname = 'sandbox_broker_persist_verified_receipt_pair'
      AND pg_catalog.oidvectortypes(procedure.proargtypes)
          = 'jsonb, bytea, bytea, bytea, bytea, timestamp with time zone';

    IF function_oid IS NULL
       OR owner_oid <> (SELECT oid FROM pg_catalog.pg_roles WHERE rolname = 'sandbox_broker_cleanup_owner') THEN
        RAISE EXCEPTION 'verified receipt persistence function owner or signature is invalid';
    END IF;

    FOR grantee IN
        SELECT DISTINCT role.rolname
        FROM pg_catalog.pg_proc procedure
        CROSS JOIN LATERAL pg_catalog.aclexplode(
            COALESCE(procedure.proacl, pg_catalog.acldefault('f', procedure.proowner))
        ) privilege
        JOIN pg_catalog.pg_roles role ON role.oid = privilege.grantee
        WHERE procedure.oid = function_oid
          AND privilege.grantee NOT IN (owner_oid, supervisor_oid)
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION public.sandbox_broker_persist_verified_receipt_pair(JSONB, BYTEA, BYTEA, BYTEA, BYTEA, TIMESTAMPTZ) FROM %I CASCADE',
            grantee.rolname
        );
    END LOOP;

    EXECUTE 'REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.sandbox_broker_persist_verified_receipt_pair(JSONB, BYTEA, BYTEA, BYTEA, BYTEA, TIMESTAMPTZ) FROM sandbox_broker_supervisor CASCADE';
END;
$function_acl$;

REVOKE CREATE ON SCHEMA public FROM sandbox_broker_receipt_owner;
COMMIT;
