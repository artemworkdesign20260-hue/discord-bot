-- Run once in Neon SQL Editor as the owner of public.grox_orders.
-- Runtime code intentionally does not ALTER tables or create indexes.
-- Existing rows receive generation 0 and no owner; active orders can be claimed
-- only after the lease-aware worker is deployed and explicitly claims them.

BEGIN;

ALTER TABLE public.grox_orders
    ADD COLUMN IF NOT EXISTS lease_owner UUID;

ALTER TABLE public.grox_orders
    ADD COLUMN IF NOT EXISTS lease_generation BIGINT NOT NULL DEFAULT 0;

ALTER TABLE public.grox_orders
    ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ;

-- The existing grox_runtime table-level UPDATE grant covers these columns.
-- No extra privilege or extension is required.

COMMIT;
