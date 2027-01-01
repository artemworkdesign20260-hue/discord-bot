import unittest
from pathlib import Path


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "20270101q_sandbox_broker_receipt_key_immutability.sql"
)


class SandboxBrokerReceiptKeyImmutabilityMigrationTests(unittest.TestCase):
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

    def test_migration_preflights_trigger_owner_privileges(self):
        preflight = self.sql.split("DO $preflight$", 1)[1].split("$preflight$;", 1)[0]
        self.assertIn("rolname = CURRENT_USER", preflight)
        self.assertIn("rolsuper OR rolname = 'sandbox_broker_receipt_owner'", preflight)
        self.assertIn("pg_catalog.pg_has_role(", preflight)
        self.assertIn("'sandbox_broker_receipt_owner', 'USAGE'", preflight)
        self.assertIn("rolname = 'sandbox_broker_receipt_owner'", preflight)
        self.assertIn("requires effective owner-role privileges or a database superuser", preflight)
        self.assertIn("pg_catalog.has_schema_privilege(CURRENT_USER, 'public', 'CREATE')", preflight)
        self.assertIn("'public.sandbox_broker_receipt_keys', 'TRIGGER'", preflight)
        self.assertIn("requires CREATE on public and TRIGGER on the receipt key table", preflight)
        self.assertIn(
            "ALTER FUNCTION public.sandbox_broker_guard_receipt_key_mutation()\\n    OWNER TO sandbox_broker_receipt_owner",
            self.sql,
        )

    def test_key_identity_and_material_are_immutable(self):
        body = self.sql.split("AS $guard_receipt_key$", 1)[1].split("$guard_receipt_key$;", 1)[0]
        for field in (
            "NEW.purpose IS DISTINCT FROM OLD.purpose",
            "NEW.issuer IS DISTINCT FROM OLD.issuer",
            "NEW.key_id IS DISTINCT FROM OLD.key_id",
            "NEW.public_key IS DISTINCT FROM OLD.public_key",
            "NEW.not_before IS DISTINCT FROM OLD.not_before",
            "NEW.not_after IS DISTINCT FROM OLD.not_after",
            "NEW.created_at IS DISTINCT FROM OLD.created_at",
        ):
            with self.subTest(field=field):
                self.assertIn(field, body)

    def test_revocation_is_irreversible_and_delete_is_blocked(self):
        body = self.sql.split("AS $guard_receipt_key$", 1)[1].split("$guard_receipt_key$;", 1)[0]
        self.assertIn("IF TG_OP IN ('DELETE', 'TRUNCATE') THEN", body)
        self.assertIn("OLD.revoked_at IS NOT NULL", body)
        self.assertIn("NEW.revoked_at IS DISTINCT FROM OLD.revoked_at", body)
        self.assertIn("BEFORE UPDATE OR DELETE", self.sql)
        self.assertIn("BEFORE TRUNCATE", self.sql)
        self.assertIn("TG_OP IN ('DELETE', 'TRUNCATE')", body)
        self.assertIn("FOR EACH ROW", self.sql)
        self.assertIn("FOR EACH STATEMENT", self.sql)


if __name__ == "__main__":
    unittest.main()
