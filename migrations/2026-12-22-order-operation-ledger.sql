-- Durable, provider-neutral operation intent/result ledger.
-- This file is exercised only against disposable PostgreSQL in CI. It is not
-- applied to Neon by application startup or by this change.
--
-- Deliberately no FK to grox_orders: provider evidence must survive order-row
-- archival/deletion. Retention/archival is an explicit operator policy.

BEGIN;

CREATE TABLE IF NOT EXISTS public.grox_order_operations (
    operation_id UUID PRIMARY KEY,
    order_id BIGINT NOT NULL,
    operation_key TEXT NOT NULL CHECK (length(btrim(operation_key)) > 0),
    provider TEXT NOT NULL CHECK (provider IN ('github', 'render', 'discord')),
    operation_kind TEXT NOT NULL CHECK (length(btrim(operation_kind)) > 0),
    state TEXT NOT NULL CHECK (state IN (
        'PLANNED', 'SUBMISSION_POSSIBLE', 'OUTCOME_UNKNOWN',
        'CONFIRMED', 'REJECTED_NO_EFFECT'
    )),
    provider_identity JSONB NOT NULL CHECK (jsonb_typeof(provider_identity) = 'object'),
    fingerprint_version TEXT NOT NULL CHECK (length(btrim(fingerprint_version)) > 0),
    request_fingerprint TEXT NOT NULL CHECK (length(btrim(request_fingerprint)) > 0),
    result JSONB,
    last_owner_generation BIGINT NOT NULL CHECK (last_owner_generation > 0),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    intent_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    submission_possible_at TIMESTAMPTZ,
    confirmed_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (order_id, operation_key),
    CHECK (
        (state = 'CONFIRMED' AND confirmed_at IS NOT NULL AND result IS NOT NULL)
        OR (state <> 'CONFIRMED' AND confirmed_at IS NULL)
    ),
    CONSTRAINT grox_order_operations_state_attempt_consistency CHECK (
        (state = 'PLANNED' AND attempt_count = 0 AND submission_possible_at IS NULL)
        OR (
            state IN ('SUBMISSION_POSSIBLE', 'OUTCOME_UNKNOWN', 'CONFIRMED', 'REJECTED_NO_EFFECT')
            AND attempt_count > 0
            AND submission_possible_at IS NOT NULL
        )
    )
);

CREATE INDEX IF NOT EXISTS grox_order_operations_recovery_idx
    ON public.grox_order_operations (state, updated_at)
    WHERE state IN ('SUBMISSION_POSSIBLE', 'OUTCOME_UNKNOWN');

CREATE TABLE IF NOT EXISTS public.grox_order_operation_attempts (
    operation_id UUID NOT NULL
        REFERENCES public.grox_order_operations(operation_id) ON DELETE RESTRICT,
    attempt_number INTEGER NOT NULL CHECK (attempt_number > 0),
    owner_generation BIGINT NOT NULL CHECK (owner_generation > 0),
    authorized_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (operation_id, attempt_number)
);

CREATE OR REPLACE FUNCTION public.grox_record_order_operation_attempt()
RETURNS trigger LANGUAGE plpgsql AS $attempt$
BEGIN
    INSERT INTO public.grox_order_operation_attempts (
        operation_id, attempt_number, owner_generation
    )
    VALUES (
        NEW.operation_id, NEW.attempt_count, NEW.last_owner_generation
    );
    RETURN NEW;
END;
$attempt$;

DROP TRIGGER IF EXISTS grox_order_operations_record_attempt
    ON public.grox_order_operations;
CREATE TRIGGER grox_order_operations_record_attempt
AFTER UPDATE ON public.grox_order_operations
FOR EACH ROW
WHEN (OLD.state = 'PLANNED' AND NEW.state = 'SUBMISSION_POSSIBLE')
EXECUTE FUNCTION public.grox_record_order_operation_attempt();

CREATE TABLE IF NOT EXISTS public.grox_order_operation_observations (
    observation_id UUID PRIMARY KEY,
    operation_id UUID NOT NULL
        REFERENCES public.grox_order_operations(operation_id) ON DELETE RESTRICT,
    from_state TEXT NOT NULL,
    to_state TEXT NOT NULL CHECK (to_state IN (
        'CONFIRMED', 'OUTCOME_UNKNOWN', 'REJECTED_NO_EFFECT'
    )),
    evidence JSONB NOT NULL CHECK (jsonb_typeof(evidence) = 'object'),
    owner_generation BIGINT NOT NULL CHECK (owner_generation > 0),
    observed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS grox_order_operation_observations_history_idx
    ON public.grox_order_operation_observations (operation_id, observed_at);

CREATE OR REPLACE FUNCTION public.grox_reject_operation_observation_mutation()
RETURNS trigger LANGUAGE plpgsql AS $obs$
BEGIN
    RAISE EXCEPTION 'operation observations are append-only';
END;
$obs$;

DROP TRIGGER IF EXISTS grox_order_operation_observations_no_update
    ON public.grox_order_operation_observations;
CREATE TRIGGER grox_order_operation_observations_no_update
BEFORE UPDATE OR DELETE ON public.grox_order_operation_observations
FOR EACH ROW EXECUTE FUNCTION public.grox_reject_operation_observation_mutation();

CREATE OR REPLACE FUNCTION public.grox_guard_order_operation_update()
RETURNS trigger LANGUAGE plpgsql AS $guard$
BEGIN
    IF OLD.state = 'CONFIRMED' THEN
        RAISE EXCEPTION 'confirmed operation rows are immutable';
    END IF;
    IF NEW.operation_id IS DISTINCT FROM OLD.operation_id
       OR NEW.order_id IS DISTINCT FROM OLD.order_id
       OR NEW.operation_key IS DISTINCT FROM OLD.operation_key
       OR NEW.provider IS DISTINCT FROM OLD.provider
       OR NEW.operation_kind IS DISTINCT FROM OLD.operation_kind
       OR NEW.provider_identity IS DISTINCT FROM OLD.provider_identity
       OR NEW.fingerprint_version IS DISTINCT FROM OLD.fingerprint_version
       OR NEW.request_fingerprint IS DISTINCT FROM OLD.request_fingerprint
       OR NEW.intent_at IS DISTINCT FROM OLD.intent_at THEN
        RAISE EXCEPTION 'operation identity fields are immutable';
    END IF;
    IF NEW.last_owner_generation < OLD.last_owner_generation THEN
        RAISE EXCEPTION 'operation owner generation cannot move backwards';
    END IF;
    IF NEW.state IS DISTINCT FROM OLD.state THEN
        IF NOT (
            (OLD.state = 'PLANNED' AND NEW.state = 'SUBMISSION_POSSIBLE')
            OR (OLD.state = 'SUBMISSION_POSSIBLE'
                AND NEW.state IN ('OUTCOME_UNKNOWN', 'CONFIRMED', 'REJECTED_NO_EFFECT'))
            OR (OLD.state = 'OUTCOME_UNKNOWN'
                AND NEW.state IN ('CONFIRMED', 'REJECTED_NO_EFFECT'))
        ) THEN
            RAISE EXCEPTION 'invalid operation state transition: % -> %', OLD.state, NEW.state;
        END IF;
        IF OLD.state = 'PLANNED' AND NEW.state = 'SUBMISSION_POSSIBLE' THEN
            IF NEW.attempt_count <> OLD.attempt_count + 1
               OR NEW.submission_possible_at IS NULL THEN
                RAISE EXCEPTION 'submission authorization must increment attempt count and timestamp';
            END IF;
        ELSE
            IF NEW.attempt_count <> OLD.attempt_count
               OR NEW.submission_possible_at IS DISTINCT FROM OLD.submission_possible_at THEN
                RAISE EXCEPTION 'only submission authorization may change attempt metadata';
            END IF;
        END IF;
    ELSE
        IF NEW.result IS DISTINCT FROM OLD.result
           OR NEW.confirmed_at IS DISTINCT FROM OLD.confirmed_at
           OR NEW.attempt_count IS DISTINCT FROM OLD.attempt_count
           OR NEW.submission_possible_at IS DISTINCT FROM OLD.submission_possible_at
           OR NEW.last_owner_generation IS DISTINCT FROM OLD.last_owner_generation THEN
            RAISE EXCEPTION 'operation evidence and owner generation changes require a state transition';
        END IF;
    END IF;
    RETURN NEW;
END;
$guard$;

DROP TRIGGER IF EXISTS grox_order_operations_immutable_update
    ON public.grox_order_operations;
CREATE TRIGGER grox_order_operations_immutable_update
BEFORE UPDATE ON public.grox_order_operations
FOR EACH ROW EXECUTE FUNCTION public.grox_guard_order_operation_update();

CREATE OR REPLACE FUNCTION public.grox_reject_order_operation_delete()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'operation evidence is retained; deletion is forbidden';
END;
$$;

DROP TRIGGER IF EXISTS grox_order_operations_no_delete
    ON public.grox_order_operations;
CREATE TRIGGER grox_order_operations_no_delete
BEFORE DELETE ON public.grox_order_operations
FOR EACH ROW EXECUTE FUNCTION public.grox_reject_order_operation_delete();

DROP TRIGGER IF EXISTS grox_order_operation_attempts_no_update
    ON public.grox_order_operation_attempts;
CREATE TRIGGER grox_order_operation_attempts_no_update
BEFORE UPDATE OR DELETE ON public.grox_order_operation_attempts
FOR EACH ROW EXECUTE FUNCTION public.grox_reject_order_operation_delete();

-- The base migration revokes default privileges for grox_runtime. Grant only
-- the operations needed by the lease-fenced runtime: it may read/create/update
-- operation state, but attempt and observation evidence is append-only.
-- Change grox_runtime if the Render connection uses a different role.
GRANT SELECT, INSERT, UPDATE
    ON TABLE public.grox_order_operations TO grox_runtime;
GRANT INSERT
    ON TABLE public.grox_order_operation_attempts TO grox_runtime;
GRANT INSERT
    ON TABLE public.grox_order_operation_observations TO grox_runtime;

COMMIT;
