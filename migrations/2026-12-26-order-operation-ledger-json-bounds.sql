-- Bound durable Ledger JSON payloads for all writers.
-- The Python adapter enforces 8 KiB of canonical UTF-8 JSON. PostgreSQL's
-- JSONB text rendering has different whitespace/formatting, so these checks
-- use a separate 16 KiB rendered-text ceiling as a database-side backstop.
-- Existing oversized rows make VALIDATE fail closed; inspect them manually.
-- This migration is owner-run and is never applied by application startup.

BEGIN;

DO $bounds$
DECLARE
    existing_definition TEXT;
BEGIN
    SELECT regexp_replace(pg_get_expr(conbin, conrelid), '[[:space:]()]', '', 'g')
    INTO existing_definition
    FROM pg_constraint
    WHERE conrelid = 'public.grox_order_operations'::regclass
      AND conname = 'grox_order_operations_provider_identity_size_check'
      AND contype = 'c';
    IF FOUND THEN
        IF existing_definition IS DISTINCT FROM 'octet_lengthprovider_identity::text<=16384' THEN
            RAISE EXCEPTION 'existing provider identity size constraint has an unexpected definition: %', existing_definition;
        END IF;
    ELSE
        ALTER TABLE public.grox_order_operations
            ADD CONSTRAINT grox_order_operations_provider_identity_size_check
            CHECK (octet_length(provider_identity::text) <= 16384)
            NOT VALID;
    END IF;

    SELECT regexp_replace(pg_get_expr(conbin, conrelid), '[[:space:]()]', '', 'g')
    INTO existing_definition
    FROM pg_constraint
    WHERE conrelid = 'public.grox_order_operations'::regclass
      AND conname = 'grox_order_operations_result_size_check'
      AND contype = 'c';
    IF FOUND THEN
        IF existing_definition IS DISTINCT FROM 'resultISNULLORoctet_lengthresult::text<=16384' THEN
            RAISE EXCEPTION 'existing operation result size constraint has an unexpected definition: %', existing_definition;
        END IF;
    ELSE
        ALTER TABLE public.grox_order_operations
            ADD CONSTRAINT grox_order_operations_result_size_check
            CHECK (result IS NULL OR octet_length(result::text) <= 16384)
            NOT VALID;
    END IF;

    SELECT regexp_replace(pg_get_expr(conbin, conrelid), '[[:space:]()]', '', 'g')
    INTO existing_definition
    FROM pg_constraint
    WHERE conrelid = 'public.grox_order_operation_observations'::regclass
      AND conname = 'grox_order_operation_observations_evidence_size_check'
      AND contype = 'c';
    IF FOUND THEN
        IF existing_definition IS DISTINCT FROM 'octet_lengthevidence::text<=16384' THEN
            RAISE EXCEPTION 'existing observation evidence size constraint has an unexpected definition: %', existing_definition;
        END IF;
    ELSE
        ALTER TABLE public.grox_order_operation_observations
            ADD CONSTRAINT grox_order_operation_observations_evidence_size_check
            CHECK (octet_length(evidence::text) <= 16384)
            NOT VALID;
    END IF;
END;
$bounds$;

ALTER TABLE public.grox_order_operations
    VALIDATE CONSTRAINT grox_order_operations_provider_identity_size_check;
ALTER TABLE public.grox_order_operations
    VALIDATE CONSTRAINT grox_order_operations_result_size_check;
ALTER TABLE public.grox_order_operation_observations
    VALIDATE CONSTRAINT grox_order_operation_observations_evidence_size_check;

COMMIT;
