-- Run once in the Neon SQL Editor as the database owner.
-- This migration is idempotent and safe to rerun.
-- If the runtime role has a different name, change grox_runtime in the GRANT statements.

BEGIN;

CREATE TABLE IF NOT EXISTS public.grox_orders (
    order_id BIGINT PRIMARY KEY,
    discord_message_id BIGINT NOT NULL UNIQUE,
    client_id BIGINT NOT NULL,
    status TEXT NOT NULL,
    payload JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS public.grox_discord_token_reservations (
    token_fingerprint TEXT PRIMARY KEY,
    order_id BIGINT NOT NULL,
    reserved_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE SEQUENCE IF NOT EXISTS public.grox_orders_order_id_seq;

ALTER TABLE public.grox_orders
    ALTER COLUMN order_id
    SET DEFAULT nextval('public.grox_orders_order_id_seq'::regclass);

ALTER SEQUENCE public.grox_orders_order_id_seq
    OWNED BY public.grox_orders.order_id;

-- Keep the sequence at least as high as both the saved maximum and its
-- existing value. This avoids reusing IDs that may already have been allocated.
SELECT setval(
    'public.grox_orders_order_id_seq'::regclass,
    GREATEST(
        COALESCE((SELECT MAX(order_id) FROM public.grox_orders), 1000),
        (SELECT last_value FROM public.grox_orders_order_id_seq),
        1000
    ),
    true
);

-- Runtime only needs to resolve and access the explicitly granted objects.
-- Remove any legacy CREATE grant left by earlier versions of this migration.
GRANT USAGE ON SCHEMA public TO grox_runtime;
REVOKE CREATE ON SCHEMA public FROM grox_runtime;

-- Future objects created by the database owner receive no automatic
-- privileges for the runtime role. Grant only the exact permissions needed
-- for each new table/sequence explicitly below its creation.
ALTER DEFAULT PRIVILEGES FOR ROLE neondb_owner IN SCHEMA public
    REVOKE ALL ON TABLES FROM grox_runtime;
ALTER DEFAULT PRIVILEGES FOR ROLE neondb_owner IN SCHEMA public
    REVOKE ALL ON SEQUENCES FROM grox_runtime;

GRANT SELECT, INSERT, UPDATE, DELETE
    ON TABLE public.grox_orders TO grox_runtime;

GRANT SELECT, INSERT, DELETE
    ON TABLE public.grox_discord_token_reservations TO grox_runtime;

GRANT USAGE, SELECT
    ON SEQUENCE public.grox_orders_order_id_seq TO grox_runtime;

COMMIT;
