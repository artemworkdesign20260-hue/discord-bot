-- Trusted Ed25519 public keys and atomic replay storage for Worker/provider receipts.
-- Dedicated broker database only. NEVER apply to Grox production Neon.
-- Key provisioning/revocation is an out-of-band operator task; runtime roles are read/consume only.
BEGIN;

DO $preflight$
BEGIN
    IF to_regclass('public.sandbox_broker_jobs') IS NULL THEN
        RAISE EXCEPTION 'dedicated sandbox_broker_jobs base table is required';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname IN ('sandbox_broker_api', 'sandbox_broker_worker', 'sandbox_broker_supervisor')
          AND (rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls OR rolreplication)
    ) THEN
        RAISE EXCEPTION 'broker runtime roles have unsafe attributes';
    END IF;

    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'sandbox_broker_worker' AND rolcanlogin
    ) THEN
        RAISE EXCEPTION 'broker worker role must be NOLOGIN and receive no database credentials';
    END IF;
    IF EXISTS (
        SELECT 1
        FROM pg_catalog.pg_auth_members membership
        JOIN pg_catalog.pg_roles AS member_role
          ON member_role.oid IN (membership.roleid, membership.member)
        WHERE member_role.rolname IN (
            'sandbox_broker_api', 'sandbox_broker_worker', 'sandbox_broker_supervisor'
        )
    ) THEN
        RAISE EXCEPTION 'broker runtime roles must not participate in role memberships';
    END IF;
    IF EXISTS (
        SELECT 1 FROM unnest(ARRAY[
            'sandbox_broker_api', 'sandbox_broker_worker', 'sandbox_broker_supervisor'
        ]) AS required(role_name)
        WHERE NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_roles role
            WHERE role.rolname = required.role_name
        )
    ) THEN
        RAISE EXCEPTION 'dedicated broker runtime roles are required';
    END IF;
END;
$preflight$;

DO $owner_role$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'sandbox_broker_receipt_owner'
    ) THEN
        CREATE ROLE sandbox_broker_receipt_owner NOLOGIN;
    END IF;
END;
$owner_role$;

DO $owner_preflight$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_auth_members membership
        WHERE membership.roleid = (
            SELECT oid FROM pg_catalog.pg_roles
            WHERE rolname = 'sandbox_broker_receipt_owner'
        ) OR membership.member = (
            SELECT oid FROM pg_catalog.pg_roles
            WHERE rolname = 'sandbox_broker_receipt_owner'
        )
    ) THEN
        RAISE EXCEPTION 'sandbox_broker_receipt_owner must not participate in role memberships';
    END IF;
END;
$owner_preflight$;

ALTER ROLE sandbox_broker_receipt_owner
    NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
GRANT sandbox_broker_receipt_owner TO CURRENT_USER;
GRANT USAGE, CREATE ON SCHEMA public TO sandbox_broker_receipt_owner;

CREATE TABLE public.sandbox_broker_receipt_keys (
    purpose TEXT NOT NULL CHECK (purpose IN ('worker-result', 'provider-cleanup')),
    issuer TEXT NOT NULL CHECK (
        (purpose = 'worker-result' AND issuer ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$')
        OR
        (purpose = 'provider-cleanup' AND issuer ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$')
    ),
    key_id TEXT NOT NULL CHECK (key_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'),
    public_key BYTEA NOT NULL CHECK (octet_length(public_key) = 32),
    not_before TIMESTAMPTZ NOT NULL,
    not_after TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    revoked_at TIMESTAMPTZ,
    PRIMARY KEY (purpose, issuer, key_id),
    CHECK (not_after > not_before),
    CHECK (revoked_at IS NULL OR revoked_at >= created_at)
);

CREATE TABLE public.sandbox_broker_receipt_nonces (
    purpose TEXT NOT NULL,
    issuer TEXT NOT NULL,
    key_id TEXT NOT NULL,
    receipt_id TEXT NOT NULL CHECK (receipt_id ~ '^[A-Za-z0-9_-]{22,128}$'),
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (purpose, issuer, key_id, receipt_id),
    FOREIGN KEY (purpose, issuer, key_id)
        REFERENCES public.sandbox_broker_receipt_keys(purpose, issuer, key_id)
        ON DELETE RESTRICT,
    CHECK (expires_at > created_at)
);

CREATE INDEX sandbox_broker_receipt_nonces_expiry_idx
    ON public.sandbox_broker_receipt_nonces (expires_at);

ALTER TABLE public.sandbox_broker_receipt_keys OWNER TO sandbox_broker_receipt_owner;
ALTER TABLE public.sandbox_broker_receipt_nonces OWNER TO sandbox_broker_receipt_owner;

CREATE FUNCTION public.sandbox_broker_lookup_receipt_key(
    p_purpose TEXT,
    p_issuer TEXT,
    p_key_id TEXT
)
RETURNS BYTEA
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $lookup_receipt_key$
DECLARE
    result BYTEA;
BEGIN
    IF COALESCE(p_purpose, '') NOT IN ('worker-result', 'provider-cleanup')
       OR COALESCE(p_issuer, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR COALESCE(p_key_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
       OR (p_purpose = 'worker-result' AND p_issuer !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$') THEN
        RAISE EXCEPTION 'receipt key lookup arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    SELECT key_row.public_key
    INTO result
    FROM public.sandbox_broker_receipt_keys AS key_row
    WHERE key_row.purpose = p_purpose
      AND key_row.issuer = p_issuer
      AND key_row.key_id = p_key_id
      AND key_row.revoked_at IS NULL
      AND key_row.not_before <= clock_timestamp()
      AND key_row.not_after > clock_timestamp();

    RETURN result;
END;
$lookup_receipt_key$;

CREATE FUNCTION public.sandbox_broker_consume_receipt_nonces(
    p_entries JSONB,
    p_expires_at TIMESTAMPTZ
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $consume_receipt_nonces$
DECLARE
    inserted_count INTEGER;
    worker_receipt_count BIGINT;
    provider_receipt_count BIGINT;
    locked_key_count INTEGER;
BEGIN
    IF p_entries IS NULL OR jsonb_typeof(p_entries) <> 'array' THEN
        RAISE EXCEPTION 'receipt replay entries must be an array'
            USING ERRCODE = '22023';
    END IF;
    IF jsonb_array_length(p_entries) <> 2
       OR p_expires_at IS NULL
       OR p_expires_at <= clock_timestamp()
       OR p_expires_at > clock_timestamp() + INTERVAL '15 minutes' THEN
        RAISE EXCEPTION 'receipt replay arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM jsonb_array_elements(p_entries) AS item(value)
        WHERE jsonb_typeof(item.value) <> 'object'
           OR NOT (item.value ?& ARRAY['purpose', 'issuer', 'key_id', 'receipt_id'])
           OR (item.value - ARRAY['purpose', 'issuer', 'key_id', 'receipt_id']) <> '{}'::jsonb
           OR jsonb_typeof(item.value->'purpose') <> 'string'
           OR jsonb_typeof(item.value->'issuer') <> 'string'
           OR jsonb_typeof(item.value->'key_id') <> 'string'
           OR jsonb_typeof(item.value->'receipt_id') <> 'string'
           OR item.value->>'purpose' NOT IN ('worker-result', 'provider-cleanup')
           OR COALESCE(item.value->>'issuer', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
           OR (item.value->>'purpose' = 'worker-result'
               AND item.value->>'issuer' !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$')
           OR COALESCE(item.value->>'key_id', '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$'
           OR COALESCE(item.value->>'receipt_id', '') !~ '^[A-Za-z0-9_-]{22,128}$'
    ) THEN
        RAISE EXCEPTION 'receipt replay identity is invalid'
            USING ERRCODE = '22023';
    END IF;

    IF (
        SELECT count(DISTINCT (
            item.value->>'purpose', item.value->>'issuer',
            item.value->>'key_id', item.value->>'receipt_id'
        ))
        FROM jsonb_array_elements(p_entries) AS item(value)
    ) <> 2 THEN
        RAISE EXCEPTION 'receipt replay identities must be distinct'
            USING ERRCODE = '22023';
    END IF;

    SELECT
        count(*) FILTER (WHERE item.value->>'purpose' = 'worker-result'),
        count(*) FILTER (WHERE item.value->>'purpose' = 'provider-cleanup')
    INTO worker_receipt_count, provider_receipt_count
    FROM jsonb_array_elements(p_entries) AS item(value);

    IF worker_receipt_count <> 1 OR provider_receipt_count <> 1 THEN
        RAISE EXCEPTION 'exactly one Worker receipt and one provider receipt are required'
            USING ERRCODE = '22023';
    END IF;

    -- Keep opportunistic cleanup bounded. This delete remains committed even
    -- when the nested insert block returns false for a replay.
    WITH expired AS (
        SELECT nonce_row.ctid
        FROM public.sandbox_broker_receipt_nonces AS nonce_row
        WHERE nonce_row.expires_at <= clock_timestamp()
        ORDER BY nonce_row.expires_at ASC
        LIMIT 500
        FOR UPDATE SKIP LOCKED
    )
    DELETE FROM public.sandbox_broker_receipt_nonces AS nonce_row
    USING expired
    WHERE nonce_row.ctid = expired.ctid;

    -- Lock both active trust-key rows until this transaction commits. This
    -- serializes receipt consumption against operator revocation: a concurrent
    -- revoke either wins before this check (and consumption fails), or waits
    -- until the accepted receipt pair has been committed.
    PERFORM key_row.purpose
    FROM public.sandbox_broker_receipt_keys AS key_row
    JOIN jsonb_to_recordset(p_entries) AS entry(
        purpose TEXT, issuer TEXT, key_id TEXT, receipt_id TEXT
    )
      ON key_row.purpose = entry.purpose
     AND key_row.issuer = entry.issuer
     AND key_row.key_id = entry.key_id
    WHERE key_row.revoked_at IS NULL
      AND key_row.not_before <= clock_timestamp()
      AND key_row.not_after > clock_timestamp()
    ORDER BY key_row.purpose, key_row.issuer, key_row.key_id
    FOR SHARE OF key_row;

    GET DIAGNOSTICS locked_key_count = ROW_COUNT;
    IF locked_key_count <> 2 THEN
        RETURN FALSE;
    END IF;

    -- The exception block is a PostgreSQL subtransaction. If either receipt
    -- ID is already consumed, neither nonce is stored.
    BEGIN
        INSERT INTO public.sandbox_broker_receipt_nonces (
            purpose, issuer, key_id, receipt_id, expires_at
        )
        SELECT
            entry.purpose, entry.issuer, entry.key_id, entry.receipt_id, p_expires_at
        FROM jsonb_to_recordset(p_entries) AS entry(
            purpose TEXT, issuer TEXT, key_id TEXT, receipt_id TEXT
        )
        JOIN public.sandbox_broker_receipt_keys AS key_row
          ON key_row.purpose = entry.purpose
         AND key_row.issuer = entry.issuer
         AND key_row.key_id = entry.key_id
        WHERE key_row.revoked_at IS NULL
          AND key_row.not_before <= clock_timestamp()
          AND key_row.not_after > clock_timestamp()
        ON CONFLICT (purpose, issuer, key_id, receipt_id) DO NOTHING;

        GET DIAGNOSTICS inserted_count = ROW_COUNT;
        IF inserted_count <> 2 THEN
            RAISE EXCEPTION 'receipt replay or inactive key'
                USING ERRCODE = '23505';
        END IF;
    EXCEPTION WHEN unique_violation THEN
        RETURN FALSE;
    END;

    RETURN TRUE;
END;
$consume_receipt_nonces$;

ALTER FUNCTION public.sandbox_broker_lookup_receipt_key(TEXT, TEXT, TEXT)
    OWNER TO sandbox_broker_receipt_owner;
ALTER FUNCTION public.sandbox_broker_consume_receipt_nonces(JSONB, TIMESTAMPTZ)
    OWNER TO sandbox_broker_receipt_owner;

REVOKE ALL ON TABLE public.sandbox_broker_receipt_keys,
    public.sandbox_broker_receipt_nonces
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_lookup_receipt_key(TEXT, TEXT, TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_consume_receipt_nonces(JSONB, TIMESTAMPTZ)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE;

GRANT EXECUTE ON FUNCTION public.sandbox_broker_lookup_receipt_key(TEXT, TEXT, TEXT)
    TO sandbox_broker_supervisor;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_consume_receipt_nonces(JSONB, TIMESTAMPTZ)
    TO sandbox_broker_supervisor;
GRANT USAGE ON SCHEMA public TO sandbox_broker_supervisor;

REVOKE CREATE ON SCHEMA public FROM sandbox_broker_receipt_owner;
REVOKE sandbox_broker_receipt_owner FROM CURRENT_USER;
COMMIT;
