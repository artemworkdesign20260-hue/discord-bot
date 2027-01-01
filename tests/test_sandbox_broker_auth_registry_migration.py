import unittest
from pathlib import Path


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "20270101i_sandbox_broker_auth_registry.sql"
)


class SandboxBrokerAuthRegistryMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = MIGRATION.read_text(encoding="utf-8")

    def test_migration_is_atomic_and_requires_dedicated_broker_schema(self):
        lines = [line.strip() for line in self.sql.splitlines() if line.strip()]
        self.assertEqual(lines[0], "-- Authentication registry and durable anti-replay storage for the dedicated QA broker.")
        self.assertEqual(lines[-1], "COMMIT;")
        self.assertIn("BEGIN;", self.sql)
        self.assertIn("sandbox_broker_jobs", self.sql)
        self.assertIn("NEVER apply to Grox production Neon", self.sql)

    def test_runtime_roles_are_required_and_isolated(self):
        preflight = self.sql.split("DO $preflight$", 1)[1].split("$preflight$;", 1)[0]
        for role in ("sandbox_broker_api", "sandbox_broker_worker", "sandbox_broker_supervisor"):
            self.assertIn(role, preflight)
        self.assertIn("pg_catalog.pg_auth_members", preflight)
        self.assertIn("must not participate in role memberships", preflight)

    def test_credentials_store_only_encrypted_secret_material(self):
        credentials = self.sql.split("CREATE TABLE IF NOT EXISTS public.sandbox_broker_credentials", 1)[1].split(");", 1)[0]
        self.assertIn("encrypted_secret BYTEA NOT NULL", credentials)
        self.assertIn("encryption_key_ref TEXT NOT NULL", credentials)
        self.assertIn("credential_version BIGINT", credentials)
        self.assertIn("revoked_at TIMESTAMPTZ", credentials)
        self.assertNotRegex(credentials, r"(?m)^\s*secret\s+(?:TEXT|BYTEA)\b")

    def test_nonce_registry_has_durable_unique_key_and_expiry_index(self):
        nonces = self.sql.split("CREATE TABLE IF NOT EXISTS public.sandbox_broker_request_nonces", 1)[1].split(");", 1)[0]
        self.assertIn("PRIMARY KEY (key_id, nonce)", nonces)
        self.assertIn("expires_at TIMESTAMPTZ NOT NULL", nonces)
        self.assertIn("sandbox_broker_request_nonces_expiry_idx", self.sql)

    def test_credential_lookup_is_security_definer_and_hides_revoked_keys(self):
        function = self.sql.split("AS $get_credential$", 1)[1].split("$get_credential$;", 1)[0]
        header = self.sql.split("AS $get_credential$", 1)[0]
        self.assertIn("SECURITY DEFINER", header)
        self.assertIn("SET search_path = pg_catalog", header)
        self.assertIn("credential.revoked_at IS NULL", function)
        self.assertIn("encrypted_secret", function)

    def test_nonce_consumption_is_atomic_bounded_and_revocation_aware(self):
        function = self.sql.split("AS $consume_nonce$", 1)[1].split("$consume_nonce$;", 1)[0]
        self.assertIn("ON CONFLICT (key_id, nonce) DO NOTHING", function)
        self.assertIn("RETURN FOUND", function)
        self.assertIn("credential.revoked_at IS NULL", function)
        self.assertIn("p_credential_version BIGINT", self.sql)
        self.assertIn("credential.credential_version = p_credential_version", function)
        self.assertEqual(function.count("credential.credential_version = p_credential_version"), 2)
        self.assertIn("FOR SHARE OF credential", function)
        self.assertIn("GET DIAGNOSTICS locked_credential_count = ROW_COUNT", function)
        self.assertLess(function.index("FOR SHARE OF credential"), function.index("INSERT INTO public.sandbox_broker_request_nonces"))
        self.assertIn("DELETE FROM public.sandbox_broker_request_nonces AS nonce_row", function)
        self.assertIn("LIMIT 500", function)
        self.assertIn("FOR UPDATE SKIP LOCKED", function)
        self.assertIn("INTERVAL '15 minutes'", function)

    def test_runtime_roles_receive_only_narrow_function_execution(self):
        self.assertIn("REVOKE ALL ON TABLE public.sandbox_broker_credentials", self.sql)
        self.assertIn("REVOKE ALL ON FUNCTION public.sandbox_broker_get_credential(TEXT)", self.sql)
        self.assertIn("TO sandbox_broker_api", self.sql)
        self.assertIn("GRANT USAGE ON SCHEMA public TO sandbox_broker_api", self.sql)
        self.assertIn("FROM PUBLIC, sandbox_broker_worker, sandbox_broker_supervisor", self.sql)
        self.assertNotIn("GRANT SELECT ON public.sandbox_broker_credentials", self.sql)

    def test_docs_distinguish_staged_schema_from_live_broker_runtime(self):
        docs = (
            Path(__file__).resolve().parents[1]
            / "docs"
            / "isolated-generated-project-qa-runner.md"
        ).read_text(encoding="utf-8")
        self.assertIn("has not been applied or configured anywhere", docs)
        self.assertIn("No live HTTP service, KMS-backed credential lifecycle", docs)
        self.assertIn("not a public or production-ready API", docs)

    def test_auth_owner_is_nologin_and_migration_membership_is_revoked(self):
        self.assertIn("CREATE ROLE sandbox_broker_auth_owner NOLOGIN", self.sql)
        self.assertIn("ALTER ROLE sandbox_broker_auth_owner", self.sql)
        self.assertIn("GRANT sandbox_broker_auth_owner TO CURRENT_USER", self.sql)
        self.assertIn("REVOKE sandbox_broker_auth_owner FROM CURRENT_USER", self.sql)


if __name__ == "__main__":
    unittest.main()
