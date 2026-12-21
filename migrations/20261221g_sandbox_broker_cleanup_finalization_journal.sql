-- Immutable audit journal for a future atomic cleanup finalizer.
-- This migration creates storage only: it does not finalize jobs or release quota.

DO $roles$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_roles WHERE rolname = 'sandbox_broker_cleanup_owner'
    ) THEN
        RAISE EXCEPTION 'sandbox_broker_cleanup_owner role must exist first';
    END IF;
END;
$roles$;

-- Observations are evidence, not mutable status rows. Preserve their identity
-- and verification metadata for the lifetime of any finalization reference.
DO $constraint$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'sandbox_broker_provider_observations_finalization_identity'
          AND conrelid = 'public.sandbox_broker_provider_observations'::regclass
    ) THEN
        ALTER TABLE public.sandbox_broker_provider_observations
            ADD CONSTRAINT sandbox_broker_provider_observations_finalization_identity
            UNIQUE (
                observation_id, resource_key, job_id, provider, account_scope,
                resource_id, status, authoritative
            );
    END IF;
END;
$constraint$;

CREATE TABLE IF NOT EXISTS public.sandbox_broker_cleanup_finalizations (
    job_id TEXT PRIMARY KEY
        REFERENCES public.sandbox_broker_jobs(job_id) ON DELETE RESTRICT,
    resource_key TEXT NOT NULL,
    provider TEXT NOT NULL,
    account_scope TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    observation_id BIGINT NOT NULL,
    observed_status TEXT NOT NULL
        CHECK (observed_status IN ('TERMINATED', 'ABSENT')),
    authoritative BOOLEAN NOT NULL CHECK (authoritative = TRUE),
    outcome_candidate TEXT NOT NULL
        CHECK (outcome_candidate IN (
            'PASS', 'FAIL', 'CANNOT_VERIFY', 'INFRA_ERROR', 'TIMEOUT', 'CANCELLED'
        )),
    final_state TEXT NOT NULL
        CHECK (final_state IN (
            'PASS', 'FAIL', 'CANNOT_VERIFY', 'INFRA_ERROR', 'TIMEOUT', 'CANCELLED'
        )),
    cleanup_revision BIGINT NOT NULL CHECK (cleanup_revision >= 1),
    resource_revision BIGINT NOT NULL CHECK (resource_revision >= 1),
    supervisor_id TEXT NOT NULL
        CHECK (supervisor_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'),
    finalized_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),

    CONSTRAINT sandbox_broker_cleanup_finalizations_candidate_matches_state
        CHECK (final_state = outcome_candidate),
    CONSTRAINT sandbox_broker_cleanup_finalizations_resource_identity
        FOREIGN KEY (resource_key, job_id, provider, account_scope, resource_id)
        REFERENCES public.sandbox_broker_resources
            (resource_key, job_id, provider, account_scope, resource_id)
        ON DELETE RESTRICT,
    CONSTRAINT sandbox_broker_cleanup_finalizations_observation_identity
        FOREIGN KEY (
            observation_id, resource_key, job_id, provider, account_scope,
            resource_id, observed_status, authoritative
        )
        REFERENCES public.sandbox_broker_provider_observations (
            observation_id, resource_key, job_id, provider, account_scope,
            resource_id, status, authoritative
        )
        ON DELETE RESTRICT
);

CREATE OR REPLACE FUNCTION public.sandbox_broker_reject_audit_mutation()
RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $reject_audit_mutation$
BEGIN
    RAISE EXCEPTION 'broker cleanup audit evidence is append-only'
        USING ERRCODE = '55000';
END;
$reject_audit_mutation$;

REVOKE ALL ON FUNCTION public.sandbox_broker_reject_audit_mutation()
    FROM PUBLIC;

DROP TRIGGER IF EXISTS sandbox_broker_provider_observations_append_only
    ON public.sandbox_broker_provider_observations;
CREATE TRIGGER sandbox_broker_provider_observations_append_only
    BEFORE UPDATE OR DELETE ON public.sandbox_broker_provider_observations
    FOR EACH ROW
    EXECUTE FUNCTION public.sandbox_broker_reject_audit_mutation();

DROP TRIGGER IF EXISTS sandbox_broker_cleanup_finalizations_append_only
    ON public.sandbox_broker_cleanup_finalizations;
CREATE TRIGGER sandbox_broker_cleanup_finalizations_append_only
    BEFORE UPDATE OR DELETE ON public.sandbox_broker_cleanup_finalizations
    FOR EACH ROW
    EXECUTE FUNCTION public.sandbox_broker_reject_audit_mutation();

REVOKE ALL PRIVILEGES ON public.sandbox_broker_cleanup_finalizations
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor, sandbox_broker_provisioner;
GRANT SELECT, INSERT ON public.sandbox_broker_cleanup_finalizations
    TO sandbox_broker_cleanup_owner;
