-- Make trusted receipt key identities append-only with one-way revocation.
-- Key rotation must insert a new key_id and revoke the old key; never replace
-- public-key bytes under an existing identity while verification is in flight.
-- Dedicated broker database only. NEVER apply to Grox production Neon.
BEGIN;

DO $preflight$
BEGIN
    IF to_regclass('public.sandbox_broker_receipt_keys') IS NULL
       OR NOT EXISTS (
           SELECT 1 FROM pg_catalog.pg_roles
           WHERE rolname = 'sandbox_broker_receipt_owner'
             AND NOT rolcanlogin AND NOT rolsuper AND NOT rolcreatedb
             AND NOT rolcreaterole AND NOT rolbypassrls AND NOT rolreplication
       ) THEN
        RAISE EXCEPTION 'dedicated receipt trust registry and owner role are required';
    END IF;

    -- The prior registry migration deliberately removes its temporary
    -- owner-role membership from CURRENT_USER. A later migration must run as
    -- the table owner, a member of that owner role, or a database superuser;
    -- otherwise CREATE TRIGGER would fail after partial DDL on some hosts.
    -- Membership with SET ROLE capability is not enough: this migration
    -- does not issue SET ROLE, so the owner privileges must be immediately
    -- available to CURRENT_USER. Also allow the owner role itself and
    -- superusers. The registry migration prohibits other memberships.
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolname = CURRENT_USER
          AND (rolsuper OR rolname = 'sandbox_broker_receipt_owner')
    ) AND NOT pg_catalog.pg_has_role(
        CURRENT_USER, 'sandbox_broker_receipt_owner', 'USAGE'
    ) THEN
        RAISE EXCEPTION
            'receipt key immutability migration requires effective owner-role privileges or a database superuser';
    END IF;

    -- CREATE FUNCTION requires CREATE on the target schema, while CREATE
    -- TRIGGER requires TRIGGER on the table and EXECUTE on the trigger
    -- function. The owner role deliberately has no CREATE on public, so
    -- owner-role inheritance alone cannot satisfy the full DDL contract.
    IF NOT pg_catalog.has_schema_privilege(CURRENT_USER, 'public', 'CREATE')
       OR NOT pg_catalog.has_table_privilege(
           CURRENT_USER, 'public.sandbox_broker_receipt_keys', 'TRIGGER'
       ) THEN
        RAISE EXCEPTION
            'receipt key immutability migration requires CREATE on public and TRIGGER on the receipt key table';
    END IF;
END;
$preflight$;

CREATE FUNCTION public.sandbox_broker_guard_receipt_key_mutation()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog
AS $guard_receipt_key$
BEGIN
    IF TG_OP IN ('DELETE', 'TRUNCATE') THEN
        RAISE EXCEPTION 'trusted receipt key records are append-only'
            USING ERRCODE = '55000';
    END IF;

    IF NEW.purpose IS DISTINCT FROM OLD.purpose
       OR NEW.issuer IS DISTINCT FROM OLD.issuer
       OR NEW.key_id IS DISTINCT FROM OLD.key_id
       OR NEW.public_key IS DISTINCT FROM OLD.public_key
       OR NEW.not_before IS DISTINCT FROM OLD.not_before
       OR NEW.not_after IS DISTINCT FROM OLD.not_after
       OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION 'trusted receipt key identity and key material are immutable'
            USING ERRCODE = '55000';
    END IF;

    IF OLD.revoked_at IS NOT NULL
       AND NEW.revoked_at IS DISTINCT FROM OLD.revoked_at THEN
        RAISE EXCEPTION 'trusted receipt key revocation is irreversible'
            USING ERRCODE = '55000';
    END IF;

    IF NEW.revoked_at IS NOT NULL
       AND NEW.revoked_at < OLD.created_at THEN
        RAISE EXCEPTION 'trusted receipt key revocation timestamp is invalid'
            USING ERRCODE = '22023';
    END IF;

    RETURN NEW;
END;
$guard_receipt_key$;

-- Keep the guard function under the same dedicated NOLOGIN owner as the
-- immutable trust registry; the migration executor must not remain its owner.
ALTER FUNCTION public.sandbox_broker_guard_receipt_key_mutation()
    OWNER TO sandbox_broker_receipt_owner;

REVOKE ALL ON FUNCTION public.sandbox_broker_guard_receipt_key_mutation()
    FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE;

CREATE TRIGGER sandbox_broker_receipt_keys_immutable
BEFORE UPDATE OR DELETE ON public.sandbox_broker_receipt_keys
FOR EACH ROW
EXECUTE FUNCTION public.sandbox_broker_guard_receipt_key_mutation();

CREATE TRIGGER sandbox_broker_receipt_keys_no_truncate
BEFORE TRUNCATE ON public.sandbox_broker_receipt_keys
FOR EACH STATEMENT
EXECUTE FUNCTION public.sandbox_broker_guard_receipt_key_mutation();

COMMIT;
