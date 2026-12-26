-- Bound durable Ledger JSON payloads for all writers.
-- The Python adapter enforces 8 KiB of canonical UTF-8 JSON. PostgreSQL's
-- JSONB text rendering has different whitespace/formatting, so these checks
-- use a separate 16 KiB rendered-text ceiling as a database-side backstop.
-- Existing oversized rows make VALIDATE fail closed; inspect them manually.
-- This migration is owner-run and is never applied by application startup.

BEGIN;

DO $bounds$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.grox_order_operations'::regclass
          AND conname = 'grox_order_operations_provider_identity_size_check'
    ) THEN
        ALTER TABLE public.grox_order_operations
            ADD CONSTRAINT grox_order_operations_provider_identity_size_check
            CHECK (octet_length(provider_identity::text) <= 16384)
            NOT VALID;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.grox_order_operations'::regclass
          AND conname = 'grox_order_operations_result_size_check'
    ) THEN
        ALTER TABLE public.grox_order_operations
            ADD CONSTRAINT grox_order_operations_result_size_check
            CHECK (
                result IS NULL OR octet_length(result::text) <= 16384
            )
            NOT VALID;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'public.grox_order_operation_observations'::regclass
          AND conname = 'grox_order_operation_observations_evidence_size_check'
    ) THEN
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
