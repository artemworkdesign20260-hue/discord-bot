import unittest
from pathlib import Path


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "20270101o_sandbox_broker_assignment_history_schema_guard.sql"
)


class SandboxBrokerAssignmentHistorySchemaGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = MIGRATION.read_text(encoding="utf-8")

    def test_guard_is_atomic_and_dedicated_broker_only(self):
        lines = [
            line.strip() for line in self.sql.splitlines()
            if line.strip() and not line.lstrip().startswith("--")
        ]
        self.assertEqual(lines[0], "BEGIN;")
        self.assertEqual(lines[-1], "COMMIT;")
        self.assertIn("NEVER apply to Grox production Neon", self.sql)

    def test_guard_checks_exact_column_types_and_nullability(self):
        for expected in (
            "('job_id', 'text')",
            "('attempt_count', 'integer')",
            "('lease_revision', 'bigint')",
            "('artifact_sha256', 'character(64)')",
            "('assigned_at', 'timestamp with time zone')",
            "actual_type IS DISTINCT FROM required_column.data_type",
            "actual_not_null IS DISTINCT FROM TRUE",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, self.sql)

    def test_guard_checks_primary_unique_and_restrict_foreign_keys(self):
        self.assertIn("constraint_row.contype = 'p'", self.sql)
        self.assertIn("constraint_row.contype = 'u'", self.sql)
        self.assertIn("constraint_row.contype = 'f'", self.sql)
        self.assertGreaterEqual(self.sql.count("constraint_row.convalidated"), 4)
        self.assertIn("constraint_row.confdeltype = 'r'", self.sql)
        self.assertIn("ARRAY[job_id_attnum, attempt_count_attnum]", self.sql)
        self.assertIn("ARRAY[worker_id_attnum]", self.sql)

    def test_guard_compares_complete_check_expressions(self):
        self.assertIn("pg_catalog.pg_get_expr(constraint_row.conbin, constraint_row.conrelid)", self.sql)
        self.assertIn("actual_definition IS DISTINCT FROM pg_catalog.regexp_replace(", self.sql)
        .replace("required_check.expected_expression,","required_check.expected_expression,", "g")
        self.assertNotIn("required_check.required_tokens", self.sql)
        for expected in (
            "^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$",
            "^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$",
            "^[0-9a-f]{64}$",
            "platform = ''Discord''::text",
            "qa_profile = ''discord-offline-v1''::text",
            "assigned_at <= lease_deadline_at",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, self.sql)

    def test_guard_rejects_missing_check_constraints_and_rls(self):
        self.assertIn("relation.relrowsecurity", self.sql)
        self.assertIn("constraint_row.contype = 'c'", self.sql)
        self.assertIn("< 9", self.sql)
        self.assertIn("RAISE EXCEPTION", self.sql)
        for constraint_name in (
            "sandbox_broker_worker_assignments_tenant_id_check",
            "sandbox_broker_worker_assignments_attempt_count_check",
            "sandbox_broker_worker_assignments_worker_id_check",
            "sandbox_broker_worker_assignments_lease_revision_check",
            "sandbox_broker_worker_assignments_artifact_sha256_check",
            "sandbox_broker_worker_assignments_platform_check",
            "sandbox_broker_worker_assignments_qa_profile_check",
            "sandbox_broker_worker_assignments_runner_image_digest_check",
            "sandbox_broker_worker_assignments_check",
        ):
            with self.subTest(constraint_name=constraint_name):
                self.assertIn(constraint_name, self.sql)


if __name__ == "__main__":
    unittest.main()
