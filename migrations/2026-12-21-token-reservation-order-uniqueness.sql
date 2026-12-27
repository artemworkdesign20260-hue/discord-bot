-- Run once with a Neon database role that owns grox_discord_token_reservations.
-- Existing duplicate order reservations are reported, never silently deleted.
BEGIN;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM public.grox_discord_token_reservations
        GROUP BY order_id
        HAVING COUNT(*) > 1
    ) THEN
        RAISE EXCEPTION
            'Cannot enforce one token reservation per order: duplicate order_id rows exist. Review them manually before rerunning this migration.';
    END IF;
END;
$$;

CREATE UNIQUE INDEX IF NOT EXISTS
    grox_discord_token_reservations_order_id_key
ON public.grox_discord_token_reservations (order_id);

COMMIT;
