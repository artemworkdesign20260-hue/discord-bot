import pathlib
import unittest


MIGRATION = pathlib.Path(
    "migrations/20261220e_sandbox_broker_base.sql"
)


class SandboxBrokerBaseMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = MIGRATION.read_text(encoding="utf-8")

    def test_migration_is_atomic_and_explicitly_dedicated(self):
        lines = [
            line.strip() for line in self.sql.strip().splitlines()
            if line.strip() and not line.lstrip().startswith("--")
        ]
        self.assertEqual(lines[0], "BEGIN;")
        self.assertEqual(lines[-1], "COMMIT;")
        self.assertIn("Never apply this to Grox production Neon", self.sql)
        self.assertIn("separately provisioned broker database", self.sql)

    def test_role_preflight_runs_before_table_creation(self):
        self.assertLess(self.sql.index("DO $preflight$"), self.sql.index("CREATE TABLE"))
        for role in (
            "sandbox_broker_api",
            "sandbox_broker_worker",
            "sandbox_broker_supervisor",
        ):
            self.assertIn(role, self.sql)
        self.assertIn("must not participate in role memberships", self.sql)
        self.assertIn("must not have elevated attributes", self.sql)

    def test_table_matches_cleanup_migration_base_contract(self):
        table = self.sql.split("CREATE TABLE IF NOT EXISTS public.sandbox_broker_jobs", 1)[1]
        for column in (
            "job_id TEXT PRIMARY KEY",
            "tenant_id TEXT NOT NULL",
            "outcome_candidate JSONB",
            "revision BIGINT",
            "state TEXT",
            "updated_at TIMESTAMPTZ",
        ):
            self.assertIn(column, table)

    def test_artifact_and_profile_are_immutable_and_bounded(self):
        self.assertIn("artifact_sha256 CHAR(64)", self.sql)
        self.assertIn("artifact_ref = 'sha256:' || artifact_sha256", self.sql)
        self.assertIn("platform = 'Discord'", self.sql)
        self.assertIn("qa_profile = 'discord-offline-v1'", self.sql)
        self.assertIn("attempt_limit BETWEEN 1 AND 3", self.sql)
        self.assertIn("CHECK (attempt_count <= attempt_limit)", self.sql)
        self.assertIn("deadline_seconds INTEGER NOT NULL DEFAULT 300", self.sql)
        self.assertIn("CHECK (deadline_seconds BETWEEN 30 AND 900)", self.sql)

    def test_lease_is_all_or_nothing_and_fenced(self):
        self.assertIn("lease_token_hash CHAR(64)", self.sql)
        self.assertIn("lease_deadline_at", self.sql)
        self.assertIn("revision BIGINT NOT NULL DEFAULT 0", self.sql)
        self.assertIn("lease_deadline_at >= lease_expires_at", self.sql)
        self.assertIn("lease_deadline_at <= deadline_at", self.sql)

    def test_execution_lease_cannot_survive_outside_running_state(self):
        self.assertIn("state = 'RUNNING'\n        OR (", self.sql)
        self.assertIn("lease_owner IS NULL AND lease_token_hash IS NULL", self.sql)
        self.assertIn("lease_expires_at IS NULL AND lease_deadline_at IS NULL", self.sql)

    def test_pass_requires_all_independent_proofs_and_cleanup(self):
        passed = self.sql.split("state <> 'PASSED'", 1)[1].split("),", 1)[0]
        for proof in (
            "result_status = 'PASSED'",
            "cleanup_succeeded IS TRUE",
            "worker_isolation_confirmed IS TRUE",
            "checks_passed IS TRUE",
            "health_check_passed IS TRUE",
            "finished_at IS NOT NULL",
            "lease_owner IS NULL",
        ):
            self.assertIn(proof, passed)

    def test_existing_direct_table_grants_are_revoked_from_public_and_runtime_roles(self):
        self.assertIn("REVOKE ALL ON TABLE public.sandbox_broker_jobs", self.sql)
        revoke = self.sql.split("REVOKE ALL ON TABLE public.sandbox_broker_jobs", 1)[1].split(";", 1)[0]
        for role in ("PUBLIC", "sandbox_broker_api", "sandbox_broker_worker", "sandbox_broker_supervisor"):
            with self.subTest(role=role):
                self.assertIn(role, revoke)

    def test_no_direct_service_role_table_grants_or_worker_db_access(self):
        self.assertNotRegex(
            self.sql,
            r"(?i)GRANT\s+(?:SELECT|INSERT|UPDATE|ALL).*sandbox_broker_jobs",
        )
        self.assertIn("worker receives no database credentials", self.sql)

    def test_cleanup_metadata_is_bounded_and_free_form_result_json_is_absent(self):
        self.assertIn("octet_length(outcome_candidate::text) <= 8192", self.sql)
        self.assertIn("jsonb_typeof(outcome_candidate) = 'object'", self.sql)
        self.assertNotIn("result_metadata", self.sql)

    def test_base_migration_sorts_before_cleanup_claim_migration(self):
        base = MIGRATION
        cleanup = pathlib.Path(
            "migrations/20261220f_sandbox_broker_supervisor_cleanup_claim.sql"
        )
        self.assertLess(base.name, cleanup.name)

    def test_no_secrets_or_unbounded_log_columns_are_stored(self):
        for forbidden in (
            "discord_token", "render_api_key", "github_token",
            "groq_api_key", "gemini_api_key", "connection_string",
            "stdout", "stderr",
        ):
            self.assertNotIn(forbidden, self.sql.lower())


    def test_worker_role_is_explicitly_nologin(self):
        self.assertIn("rolname = 'sandbox_broker_worker' AND rolcanlogin", self.sql)
        self.assertIn("worker role must be NOLOGIN", self.sql)


    def test_table_acl_removes_unknown_legacy_grantees(self):
        self.assertIn("DO $table_acl_hardening$", self.sql)
        self.assertIn("pg_catalog.aclexplode", self.sql)
        self.assertIn("REVOKE ALL ON TABLE public.sandbox_broker_jobs FROM %I", self.sql)
        self.assertIn("FROM %I CASCADE", self.sql)
        self.assertIn("'sandbox_broker_job_api_owner'", self.sql)
        self.assertIn("'sandbox_broker_cleanup_owner'", self.sql)
        self.assertIn("privilege.grantee <> relation.relowner", self.sql)

if __name__ == "__main__":
    unittest.main()
