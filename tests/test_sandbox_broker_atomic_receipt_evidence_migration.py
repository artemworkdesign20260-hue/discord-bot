import unittest
from pathlib import Path


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "20270102s_sandbox_broker_atomic_receipt_evidence.sql"
)


class SandboxBrokerAtomicReceiptEvidenceMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = MIGRATION.read_text(encoding="utf-8")

    def test_assignment_window_must_have_positive_duration_in_schema_and_writer(self):
        table = self.sql.split(
            "CREATE TABLE public.sandbox_broker_verified_receipt_pairs", 1
        )[1].split(");", 1)[0]
        self.assertIn("CHECK (assigned_at < lease_deadline_at)", table)
        self.assertNotIn("CHECK (assigned_at <= lease_deadline_at)", table)

        writer = self.sql.split(
            "AS $persist_verified_receipt_pair$", 1
        )[1].split("$persist_verified_receipt_pair$;", 1)[0]
        self.assertIn(
            "(p_assignment->>'assigned_at')::TIMESTAMPTZ >= "
            "(p_assignment->>'lease_deadline_at')::TIMESTAMPTZ",
            writer,
        )

    def test_receipt_evidence_is_not_declared_as_provider_absence_proof(self):
        self.assertIn(
            "not proof of actual provider resource absence",
            self.sql,
        )
        self.assertIn(
            "provider_cleanup_status TEXT NOT NULL CHECK (provider_cleanup_status = 'DELETED')",
            self.sql,
        )


if __name__ == "__main__":
    unittest.main()
