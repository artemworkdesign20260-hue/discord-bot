import unittest
from pathlib import Path


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "20270101m_sandbox_broker_receipt_trust_registry.sql"
)


class SandboxBrokerReceiptTrustMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = MIGRATION.read_text(encoding="utf-8")

    def test_migration_is_atomic_and_dedicated_broker_only(self):
        lines = [
            line.strip() for line in self.sql.splitlines()
            if line.strip() and not line.lstrip().startswith("--")
        ]
        self.assertEqual(lines[0], "BEGIN;")
        self.assertEqual(lines[-1], "COMMIT;")
        self.assertIn("NEVER apply to Grox production Neon", self.sql)
        self.assertIn("dedicated sandbox_broker_jobs base table is required", self.sql)

    def test_registry_binds_public_keys_to_issuer_and_purpose(self):
        table = self.sql.split(
            "CREATE TABLE public.sandbox_broker_receipt_keys", 1
        )[1].split(");", 1)[0]
        for field in (
            "purpose TEXT NOT NULL",
            "issuer TEXT NOT NULL",
            "key_id TEXT NOT NULL",
            "public_key BYTEA NOT NULL CHECK (octet_length(public_key) = 32)",
            "not_before TIMESTAMPTZ NOT NULL",
            "not_after TIMESTAMPTZ NOT NULL",
            "revoked_at TIMESTAMPTZ",
            "PRIMARY KEY (purpose, issuer, key_id)",
        ):
            with self.subTest(field=field):
                self.assertIn(field, table)
        lookup = self.sql.split("AS $lookup_receipt_key$", 1)[1].split("$lookup_receipt_key$;", 1)[0]
        self.assertIn("revoked_at IS NULL", lookup)
        self.assertIn("not_before <= clock_timestamp()", lookup)
        self.assertIn("not_after > clock_timestamp()", lookup)

    def test_replay_records_are_unique_and_expiring(self):
        table = self.sql.split(
            "CREATE TABLE public.sandbox_broker_receipt_nonces", 1
        )[1].split(");", 1)[0]
        self.assertIn("PRIMARY KEY (purpose, issuer, key_id, receipt_id)", table)
        self.assertIn("REFERENCES public.sandbox_broker_receipt_keys", table)
        self.assertIn("CHECK (expires_at > created_at)", table)
        self.assertIn("sandbox_broker_receipt_nonces_expiry_idx", self.sql)

    def test_two_receipt_consumption_is_atomic(self):
        body = self.sql.split("AS $consume_receipt_nonces$", 1)[1].split("$consume_receipt_nonces$;", 1)[0]
        self.assertIn("jsonb_array_length(p_entries) <> 2", body)
        self.assertIn("BEGIN\n        INSERT INTO public.sandbox_broker_receipt_nonces", body)
        self.assertIn("GET DIAGNOSTICS inserted_count = ROW_COUNT", body)
        self.assertIn("IF inserted_count <> 2 THEN", body)
        self.assertIn("EXCEPTION WHEN unique_violation THEN", body)
        self.assertIn("RETURN FALSE;", body)
        self.assertIn("ON CONFLICT (purpose, issuer, key_id, receipt_id) DO NOTHING", body)

    def test_receipt_consumption_locks_active_keys_against_concurrent_revocation(self):
        body = self.sql.split("AS $consume_receipt_nonces$", 1)[1].split("$consume_receipt_nonces$;", 1)[0]
        self.assertIn("ORDER BY key_row.purpose, key_row.issuer, key_row.key_id", body)
        self.assertIn("FOR SHARE OF key_row", body)
        self.assertIn("GET DIAGNOSTICS locked_key_count = ROW_COUNT", body)
        self.assertIn("IF locked_key_count <> 2 THEN", body)

    def test_runtime_role_isolation_is_revalidated_at_migration_time(self):
        preflight = self.sql.split("DO $preflight$", 1)[1].split("$preflight$;", 1)[0]
        self.assertIn("rolname = 'sandbox_broker_worker' AND rolcanlogin", preflight)
        self.assertIn("broker worker role must be NOLOGIN", preflight)
        self.assertIn("pg_catalog.pg_auth_members", preflight)
        self.assertIn("member_role.oid IN (membership.roleid, membership.member)", preflight)
        self.assertIn("broker runtime roles must not participate in role memberships", preflight)

    def test_runtime_roles_cannot_read_or_mutate_registry_tables(self):
        self.assertIn(
            "FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE",
            self.sql,
        )
        self.assertIn("TO sandbox_broker_supervisor", self.sql)
        self.assertIn("REVOKE sandbox_broker_receipt_owner FROM CURRENT_USER", self.sql)
        self.assertIn("sandbox_broker_receipt_owner must not participate in role memberships", self.sql)

    def test_only_security_definer_functions_are_exposed(self):
        self.assertIn("SECURITY DEFINER", self.sql)
        self.assertIn("SET search_path = pg_catalog", self.sql)
        self.assertIn("GRANT EXECUTE ON FUNCTION public.sandbox_broker_lookup_receipt_key", self.sql)
        self.assertIn("GRANT EXECUTE ON FUNCTION public.sandbox_broker_consume_receipt_nonces", self.sql)
        self.assertNotIn("CREATE EXTENSION", self.sql)


if __name__ == "__main__":
    unittest.main()
