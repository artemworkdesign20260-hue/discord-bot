-- Authentication registry and durable anti-replay storage for the dedicated QA broker.
-- Apply only after the dedicated broker base migration and out-of-band role provisioning.
-- NEVER apply to Grox production Neon. No secrets are stored in plaintext.
BEGIN;

DO $preflight$
BEGIN
    IF to_regclass('public.sandbox_broker_jobs') IS NULL THEN
        RAISE EXCEPTION 'dedicated sandbox_broker_jobs base table is required';
    END IF;
    IF EXISTS (
        SELECT 1 FROM unnest(ARRAY[
            'sandbox_broker_api', 'sandbox_broker_worker', 'sandbox_broker_supervisor'
        ]) AS required(role_name)
        WHERE NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_roles AS runtime_role
            WHERE runtime_role.rolname = required.role_name
        )
    ) THEN
        RAISE EXCEPTION 'dedicated broker runtime roles must exist';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname IN ('sandbox_broker_api', 'sandbox_broker_worker', 'sandbox_broker_supervisor')
          AND (
              rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls
              OR rolreplication
              OR (rolcanlogin AND rolname = 'sandbox_broker_worker')
          )
    ) THEN
        RAISE EXCEPTION 'broker roles have unsafe attributes';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_auth_members membership
        JOIN pg_catalog.pg_roles AS member_role
          ON member_role.oid IN (membership.roleid, membership.member)
        WHERE member_role.rolname IN ('sandbox_broker_api', 'sandbox_broker_worker', 'sandbox_broker_supervisor')
    ) THEN
        RAISE EXCEPTION 'broker runtime roles must not participate in role memberships';
    END IF;
END;
$preflight$;

DO $owner_role$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'sandbox_broker_auth_owner'
    ) THEN
        CREATE ROLE sandbox_broker_auth_owner NOLOGIN;
    END IF;
END;
$owner_role$;

DO $owner_preflight$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_auth_members membership
        WHERE membership.roleid = (
            SELECT oid FROM pg_catalog.pg_roles WHERE rolname = 'sandbox_broker_auth_owner'
        ) OR membership.member = (
            SELECT oid FROM pg_catalog.pg_roles WHERE rolname = 'sandbox_broker_auth_owner'
        )
    ) THEN
        RAISE EXCEPTION 'sandbox_broker_auth_owner must not participate in role memberships';
    END IF;
END;
$owner_preflight$;

ALTER ROLE sandbox_broker_auth_owner
    NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
GRANT USAGE, CREATE ON SCHEMA public TO sandbox_broker_auth_owner;
GRANT sandbox_broker_auth_owner TO CURRENT_USER;

CREATE TABLE IF NOT EXISTS public.sandbox_broker_credentials (
    key_id TEXT PRIMARY KEY
        CHECK (key_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'),
    tenant_id TEXT NOT NULL
        CHECK (tenant_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'),
    encrypted_secret BYTEA NOT NULL
        CHECK (octet_length(encrypted_secret) BETWEEN 32 AND 4096),
    encryption_key_ref TEXT NOT NULL
        CHECK (encryption_key_ref ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{2,255}$'),
    credential_version BIGINT NOT NULL DEFAULT 1
        CHECK (credential_version > 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    rotated_at TIMESTAMPTZ,
    revoked_at TIMESTAMPTZ,
    CHECK (rotated_at IS NULL OR rotated_at >= created_at),
    CHECK (revoked_at IS NULL OR revoked_at >= created_at)
);

CREATE TABLE IF NOT EXISTS public.sandbox_broker_request_nonces (
    key_id TEXT NOT NULL
        REFERENCES public.sandbox_broker_credentials(key_id) ON DELETE CASCADE,
    nonce TEXT NOT NULL
        CHECK (nonce ~ '^[A-Za-z0-9_-]{22,128}$'),
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (key_id, nonce),
    CHECK (expires_at > created_at)
);

CREATE INDEX IF NOT EXISTS sandbox_broker_request_nonces_expiry_idx
    ON public.sandbox_broker_request_nonces (expires_at);

ALTER TABLE public.sandbox_broker_credentials OWNER TO sandbox_broker_auth_owner;
ALTER TABLE public.sandbox_broker_request_nonces OWNER TO sandbox_broker_auth_owner;
GRANT USAGE ON SCHEMA public TO sandbox_broker_auth_owner;
GRANT SELECT, INSERT, UPDATE, DELETE ON
    public.sandbox_broker_credentials, public.sandbox_broker_request_nonces
    TO sandbox_broker_auth_owner;

CREATE OR REPLACE FUNCTION public.sandbox_broker_get_credential(p_key_id TEXT)
RETURNS TABLE (
    tenant_id TEXT,
    encrypted_secret BYTEA,
    encryption_key_ref TEXT,
    credential_version BIGINT
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $get_credential$
BEGIN
    IF COALESCE(p_key_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$' THEN
        RAISE EXCEPTION 'broker credential identifier is invalid'
            USING ERRCODE = '22023';
    END IF;
    RETURN QUERY
    SELECT credential.tenant_id, credential.encrypted_secret,
           credential.encryption_key_ref, credential.credential_version
    FROM public.sandbox_broker_credentials AS credential
    WHERE credential.key_id = p_key_id
      AND credential.revoked_at IS NULL;
END;
$get_credential$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_consume_nonce(
    p_key_id TEXT,
    p_nonce TEXT,
    p_credential_version BIGINT,
    p_expires_at TIMESTAMPTZ
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $consume_nonce$
DECLARE
    locked_credential_count INTEGER;
BEGIN
    IF COALESCE(p_key_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(p_nonce, '') !~ '^[A-Za-z0-9_-]{22,128}$'
       OR p_credential_version IS NULL
       OR p_credential_version < 1
       OR p_expires_at IS NULL
       OR p_expires_at <= clock_timestamp()
       OR p_expires_at > clock_timestamp() + INTERVAL '15 minutes' THEN
        RAISE EXCEPTION 'broker nonce arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    -- Serialize nonce acceptance with credential revocation. A revocation
    -- committed first makes this request fail; otherwise revocation waits until
    -- the accepted nonce transaction commits.
    PERFORM credential.key_id
    FROM public.sandbox_broker_credentials AS credential
    WHERE credential.key_id = p_key_id
      AND credential.revoked_at IS NULL
      AND credential.credential_version = p_credential_version
    FOR SHARE OF credential;

    GET DIAGNOSTICS locked_credential_count = ROW_COUNT;
    IF locked_credential_count <> 1 THEN
        RETURN FALSE;
    END IF;

    -- Bound opportunistic cleanup so one authenticated request cannot trigger
    -- an unbounded delete when the nonce table has accumulated a large backlog.
    WITH expired AS (
        SELECT nonce_row.ctid
        FROM public.sandbox_broker_request_nonces AS nonce_row
        WHERE nonce_row.expires_at <= clock_timestamp()
        ORDER BY nonce_row.expires_at ASC
        LIMIT 500
        FOR UPDATE SKIP LOCKED
    )
    DELETE FROM public.sandbox_broker_request_nonces AS nonce_row
    USING expired
    WHERE nonce_row.ctid = expired.ctid;

    INSERT INTO public.sandbox_broker_request_nonces (key_id, nonce, expires_at)
    SELECT credential.key_id, p_nonce, p_expires_at
    FROM public.sandbox_broker_credentials AS credential
    WHERE credential.key_id = p_key_id
      AND credential.revoked_at IS NULL
      AND credential.credential_version = p_credential_version
    ON CONFLICT (key_id, nonce) DO NOTHING;

    RETURN FOUND;
END;
$consume_nonce$;

ALTER FUNCTION public.sandbox_broker_get_credential(TEXT)
    OWNER TO sandbox_broker_auth_owner;
ALTER FUNCTION public.sandbox_broker_consume_nonce(TEXT, TEXT, BIGINT, TIMESTAMPTZ)
    OWNER TO sandbox_broker_auth_owner;

REVOKE ALL ON TABLE public.sandbox_broker_credentials,
    public.sandbox_broker_request_nonces
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_get_credential(TEXT)
    FROM PUBLIC, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_consume_nonce(TEXT, TEXT, BIGINT, TIMESTAMPTZ)
    FROM PUBLIC, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_get_credential(TEXT)
    TO sandbox_broker_api;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_consume_nonce(TEXT, TEXT, BIGINT, TIMESTAMPTZ)
    TO sandbox_broker_api;

-- API must resolve the SECURITY DEFINER entry points in the public schema.
-- USAGE does not grant table access or object creation.
GRANT USAGE ON SCHEMA public TO sandbox_broker_api;

REVOKE CREATE ON SCHEMA public FROM sandbox_broker_auth_owner;
REVOKE sandbox_broker_auth_owner FROM CURRENT_USER;
COMMIT;
