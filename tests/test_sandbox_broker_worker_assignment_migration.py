import re
import unittest
from pathlib import Path


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "20270101k_sandbox_broker_worker_assignment.sql"
)


class SandboxBrokerWorkerAssignmentMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = MIGRATION.read_text(encoding="utf-8")

    def test_migration_is_atomic_and_refuses_production_schema_shortcuts(self):
        lines = [
            line.strip() for line in self.sql.splitlines()
            if line.strip() and not line.lstrip().startswith("--")
        ]
        self.assertEqual(lines[0], "BEGIN;")
        self.assertEqual(lines[-1], "COMMIT;")
        self.assertIn("dedicated sandbox_broker_jobs base table is required", self.sql)
        self.assertIn("NEVER apply to Grox production Neon", self.sql)
        self.assertIn("relrowsecurity", self.sql)
        self.assertIn("dedicated broker API, worker, and supervisor roles are required", self.sql)
        self.assertIn("broker worker role must remain NOLOGIN", self.sql)

    def test_assignment_columns_are_all_or_none(self):
        self.assertIn("assigned_worker_id TEXT", self.sql)
        self.assertIn("assigned_attempt_count INTEGER", self.sql)
        self.assertIn("runner_image_digest CHAR(64)", self.sql)
        self.assertIn("worker_assigned_at TIMESTAMPTZ", self.sql)
        self.assertIn("CREATE UNIQUE INDEX IF NOT EXISTS sandbox_broker_jobs_assigned_worker_id_uidx", self.sql)
        self.assertIn("WHERE assigned_worker_id IS NOT NULL", self.sql)
        constraint = self.sql.split(
            "ADD CONSTRAINT sandbox_broker_jobs_worker_assignment_shape_check CHECK",
            1,
        )[1].split(");", 1)[0]
        self.assertIn("assigned_worker_id IS NULL", constraint)
        self.assertIn("assigned_attempt_count IS NULL", constraint)
        self.assertIn("assigned_attempt_count BETWEEN 1 AND attempt_count", constraint)
        self.assertIn("runner_image_digest IS NULL", constraint)
        self.assertIn("worker_assigned_at IS NULL", constraint)
        self.assertIn("runner_image_digest ~ '^[0-9a-f]{64}$'", constraint)

    def test_assignment_function_is_security_definer_with_fixed_search_path(self):
        match = re.search(
            r"CREATE OR REPLACE FUNCTION public\.sandbox_broker_assign_worker\(.*?AS \$assign_worker\$",
            self.sql,
            re.DOTALL,
        )
        self.assertIsNotNone(match)
        header = match.group(0)
        self.assertIn("SECURITY DEFINER", header)
        self.assertIn("SET search_path = pg_catalog", header)
        self.assertIn("p_expected_attempt_count INTEGER", header)
        self.assertIn("p_expected_tenant_id TEXT", header)
        self.assertIn("p_expected_artifact_sha256 TEXT", header)
        self.assertIn("DROP FUNCTION IF EXISTS public.sandbox_broker_assign_worker(TEXT, TEXT, TEXT, BIGINT, TEXT, TEXT)", self.sql)

    def test_assignment_requires_current_live_fenced_lease(self):
        function = self.sql.split("AS $assign_worker$", 1)[1].split("$assign_worker$;", 1)[0]
        for predicate in (
            "state = 'RUNNING'",
            "lease_owner = p_supervisor_id",
            "lease_token_hash = p_lease_token_hash",
            "revision = p_expected_revision",
            "attempt_count = p_expected_attempt_count",
            "tenant_id = p_expected_tenant_id",
            "artifact_sha256 = p_expected_artifact_sha256",
            "platform = 'Discord'",
            "qa_profile = 'discord-offline-v1'",
            "lease_expires_at > clock_timestamp()",
            "lease_deadline_at > clock_timestamp()",
            "assigned_attempt_count IS DISTINCT FROM attempt_count",
        ):
            with self.subTest(predicate=predicate):
                self.assertIn(predicate, function)

    def test_only_supervisor_can_execute_assignment_function(self):
        self.assertIn("sandbox_broker_assignment_owner NOLOGIN", self.sql)
        self.assertIn("must not participate in role memberships", self.sql)
        self.assertIn("FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker CASCADE", self.sql)
        self.assertIn("TO sandbox_broker_supervisor", self.sql)
        self.assertIn("REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER", self.sql)
        self.assertIn("DO $function_acl_hardening$", self.sql)
        self.assertIn("pg_catalog.aclexplode", self.sql)
        self.assertIn("expected exactly one broker worker assignment function", self.sql)
        self.assertIn("privilege.grantee NOT IN (owner_oid, supervisor_oid)", self.sql)
        self.assertIn("REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION", self.sql)
        grants = re.findall(
            r"GRANT EXECUTE ON FUNCTION public\.sandbox_broker_assign_worker",
            self.sql,
        )
        self.assertEqual(len(grants), 1)

    def test_migration_does_not_claim_to_launch_or_attest_a_worker(self):
        self.assertIn("does not launch a worker or attest isolation", self.sql)
        self.assertNotIn("CREATE EXTENSION", self.sql)
        self.assertNotIn("http", self.sql.lower())


if __name__ == "__main__":
    unittest.main()
