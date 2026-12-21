-- Expose a point-in-time cancellation snapshot through the existing narrow
-- Provisioner lookup. This is not a lock held across a provider API call:
-- callers must still treat a cancellation racing after the read as ambiguous.
CREATE OR REPLACE FUNCTION public.sandbox_broker_get_provisioning_intent(
    p_job_id TEXT
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $get_intent_with_live_job_state$
DECLARE
    intent_record JSONB;
BEGIN
    IF NOT pg_catalog.pg_has_role(
        session_user, 'sandbox_broker_provisioner', 'member'
    ) THEN
        RAISE EXCEPTION 'provisioner role required' USING ERRCODE = '42501';
    END IF;

    IF COALESCE(p_job_id, '') !~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$' THEN
        RAISE EXCEPTION 'job ID is invalid' USING ERRCODE = '22023';
    END IF;

    SELECT pg_catalog.to_jsonb(i) || pg_catalog.jsonb_build_object(
        'cancel_requested', j.cancel_requested,
        'job_state', j.state
    )
    INTO intent_record
    FROM public.sandbox_broker_provisioning_intents AS i
    JOIN public.sandbox_broker_jobs AS j ON j.job_id = i.job_id
    WHERE i.job_id = p_job_id;

    RETURN intent_record;
END;
$get_intent_with_live_job_state$;

GRANT CREATE ON SCHEMA public TO sandbox_broker_resource_owner;
ALTER FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    OWNER TO sandbox_broker_resource_owner;
REVOKE CREATE ON SCHEMA public FROM sandbox_broker_resource_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker,
         sandbox_broker_supervisor;
GRANT EXECUTE ON FUNCTION public.sandbox_broker_get_provisioning_intent(TEXT)
    TO sandbox_broker_provisioner;
