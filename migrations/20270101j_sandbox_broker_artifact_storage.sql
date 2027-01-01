-- Immutable manifest persistence for the dedicated QA broker database.
-- Apply only after 20270101i_sandbox_broker_auth_registry.sql and role provisioning.
-- NEVER apply to Grox production Neon. This stores bounded manifests in PostgreSQL;
-- it is not a cloud object-store integration.
BEGIN;

DO $preflight$
BEGIN
    IF to_regclass('public.sandbox_broker_jobs') IS NULL
       OR to_regclass('public.sandbox_broker_credentials') IS NULL THEN
        RAISE EXCEPTION 'dedicated broker base and auth registry migrations are required';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = 'sandbox_broker_auth_owner' AND NOT rolcanlogin
    ) THEN
        RAISE EXCEPTION 'sandbox_broker_auth_owner NOLOGIN role is required';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'sandbox_broker_api'
    ) THEN
        RAISE EXCEPTION 'sandbox_broker_api role is required';
    END IF;
END;
$preflight$;

-- Temporarily grant the NOLOGIN function/table owner role to the migration
-- operator so ownership can be transferred, then revoke it before commit.
GRANT sandbox_broker_auth_owner TO CURRENT_USER;

CREATE TABLE IF NOT EXISTS public.sandbox_broker_artifacts (
    object_key TEXT PRIMARY KEY
        CHECK (object_key ~ '^v1/[0-9a-f]{64}$'),
    manifest_bytes BYTEA NOT NULL
        CHECK (octet_length(manifest_bytes) BETWEEN 12 AND 9437184),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

ALTER TABLE public.sandbox_broker_artifacts OWNER TO sandbox_broker_auth_owner;
REVOKE ALL ON TABLE public.sandbox_broker_artifacts
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;

CREATE OR REPLACE FUNCTION public.sandbox_broker_put_artifact(
    p_object_key TEXT,
    p_manifest_bytes BYTEA
)
RETURNS BOOLEAN
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $put_artifact$
BEGIN
    IF COALESCE(p_object_key, '') !~ '^v1/[0-9a-f]{64}$'
       OR p_manifest_bytes IS NULL
       OR octet_length(p_manifest_bytes) NOT BETWEEN 12 AND 9437184 THEN
        RAISE EXCEPTION 'broker artifact arguments are invalid'
            USING ERRCODE = '22023';
    END IF;

    INSERT INTO public.sandbox_broker_artifacts (object_key, manifest_bytes)
    VALUES (p_object_key, p_manifest_bytes)
    ON CONFLICT (object_key) DO NOTHING;

    RETURN FOUND;
END;
$put_artifact$;

CREATE OR REPLACE FUNCTION public.sandbox_broker_get_artifact(p_object_key TEXT)
RETURNS BYTEA
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $get_artifact$
BEGIN
    IF COALESCE(p_object_key, '') !~ '^v1/[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'broker artifact key is invalid'
            USING ERRCODE = '22023';
    END IF;
    RETURN (
        SELECT artifact.manifest_bytes
        FROM public.sandbox_broker_artifacts AS artifact
        WHERE artifact.object_key = p_object_key
    );
END;
$get_artifact$;

ALTER FUNCTION public.sandbox_broker_put_artifact(TEXT, BYTEA)
    OWNER TO sandbox_broker_auth_owner;
ALTER FUNCTION public.sandbox_broker_get_artifact(TEXT)
    OWNER TO sandbox_broker_auth_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_put_artifact(TEXT, BYTEA)
    FROM PUBLIC, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
REVOKE ALL ON FUNCTION public.sandbox_broker_get_artifact(TEXT)
    FROM PUBLIC, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_put_artifact(TEXT, BYTEA)
    TO sandbox_broker_api;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_get_artifact(TEXT)
    TO sandbox_broker_api;
GRANT USAGE ON SCHEMA public TO sandbox_broker_api;

REVOKE sandbox_broker_auth_owner FROM CURRENT_USER;

COMMIT;
