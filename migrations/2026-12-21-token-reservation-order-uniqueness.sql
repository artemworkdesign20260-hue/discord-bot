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

-- IF NOT EXISTS only checks the index name. Verify that an existing
-- same-name object is actually the required valid, ready, one-column
-- unique index; otherwise fail closed rather than silently accepting it.
DO $verify$
DECLARE
    index_is_valid BOOLEAN;
BEGIN
    SELECT
        index_metadata.indisunique
        AND index_metadata.indisvalid
        AND index_metadata.indisready
        AND index_metadata.indpred IS NULL
        AND index_metadata.indnkeyatts = 1
        AND index_metadata.indnatts = 1
        AND index_metadata.indkey[0] = (
            SELECT attribute.attnum
            FROM pg_attribute AS attribute
            WHERE attribute.attrelid = index_metadata.indrelid
              AND attribute.attname = 'order_id'
              AND NOT attribute.attisdropped
        )
    INTO index_is_valid
    FROM pg_class AS index_relation
    JOIN pg_index AS index_metadata
      ON index_metadata.indexrelid = index_relation.oid
    WHERE index_relation.oid = to_regclass(
        'public.grox_discord_token_reservations_order_id_key'
    )
      AND index_metadata.indrelid =
          'public.grox_discord_token_reservations'::regclass;

    IF index_is_valid IS DISTINCT FROM TRUE THEN
        RAISE EXCEPTION
            'grox_discord_token_reservations_order_id_key exists with an unexpected or invalid definition';
    END IF;
END;
$verify$;

COMMIT;
