-- Run once with a Neon database role that owns the Grox tables.
-- The application runtime intentionally does not have ALTER/CREATE INDEX privileges.
ALTER TABLE public.grox_discord_token_reservations
    ADD COLUMN IF NOT EXISTS bot_id TEXT;

CREATE UNIQUE INDEX IF NOT EXISTS
    grox_discord_token_reservations_bot_id_key
ON public.grox_discord_token_reservations (bot_id)
WHERE bot_id IS NOT NULL;

-- The three inspected legacy Render services report the same Discord bot ID.
-- Order 1049 is the one existing fingerprint reservation for that application.
UPDATE public.grox_discord_token_reservations
SET bot_id = '1555064928354697276'
WHERE order_id = 1049
  AND bot_id IS NULL;
