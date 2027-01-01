import unittest
from pathlib import Path


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "20261231h_sandbox_broker_outcome_finalize.sql"
)


class SandboxBrokerOutcomeFinalizeMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = MIGRATION.read_text(encoding="utf-8")

    def function_body(self, tag):
        return self.sql.split(f"AS ${tag}$", 1)[1].split(f"${tag}$;", 1)[0]

    def test_migration_is_atomic_and_preflight_precedes_function_creation(self):
        lines = self.sql.strip().splitlines()
        self.assertEqual(lines[0], "BEGIN;")
        self.assertEqual(lines[-1], "COMMIT;")
        self.assertEqual(self.sql.count("COMMIT;"), 1)
        self.assertNotIn("COMMIT; THEN", self.sql)
        self.assertEqual(sum(line == "BEGIN;" for line in self.sql.splitlines()), 1)
        self.assertEqual(sum(line == "COMMIT;" for line in self.sql.splitlines()), 1)
        self.assertLess(self.sql.index("DO $preflight$"), self.sql.index("CREATE OR REPLACE FUNCTION"))

    def test_preflight_requires_base_cleanup_columns_roles_and_no_rls(self):
        preflight = self.sql.split("DO $preflight$", 1)[1].split("$preflight$;", 1)[0]
        for column in (
            "outcome_candidate", "cleanup_lease_token_hash", "cleanup_revision",
            "cleanup_manual_review_required", "artifact_sha256", "lease_expires_at",
            "lease_deadline_at", "cleanup_lease_expires_at",
            "cleanup_lease_deadline_at", "cleanup_last_error_code",
            "last_error_code", "updated_at",
        ):
            self.assertIn(column, preflight)
        self.assertIn("sandbox_broker_supervisor", preflight)
        self.assertIn("sandbox_broker_cleanup_owner", preflight)
        self.assertIn("relrowsecurity", preflight)
        self.assertIn("pg_auth_members", preflight)
        self.assertIn("rolcanlogin", preflight)
        self.assertIn("relowner", preflight)

    def test_record_outcome_is_fenced_and_moves_only_running_to_cleanup(self):
        body = self.function_body("record_outcome")
        for predicate in (
            "state = 'RUNNING'", "lease_owner = p_supervisor_id",
            "lease_token_hash = p_lease_token_hash", "revision = p_expected_revision",
            "lease_expires_at > clock_timestamp()", "lease_deadline_at > clock_timestamp()",
        ):
            self.assertIn(predicate, body)
        self.assertIn("state = 'CLEANUP_PENDING'", body)
        self.assertIn("outcome_candidate", body)
        self.assertIn("lease_token_hash = NULL", body)
        self.assertIn("artifact_sha256 = p_artifact_sha256", body)
        self.assertIn("p_result_status IS NULL", body)

    def test_pass_candidate_requires_all_worker_proofs(self):
        body = self.function_body("record_outcome")
        self.assertIn("p_result_status = 'PASSED'", body)
        self.assertIn("p_worker_isolation_confirmed", body)
        self.assertIn("p_checks_passed", body)
        self.assertIn("p_health_check_passed", body)
        self.assertIn("p_artifact_sha256", body)

    def test_finalize_is_fenced_by_cleanup_lease_and_revision(self):
        body = self.function_body("finish_cleanup")
        for predicate in (
            "state = 'CLEANUP_PENDING'",
            "cleanup_lease_owner = p_supervisor_id",
            "cleanup_lease_token_hash = p_lease_token_hash",
            "cleanup_revision = p_expected_cleanup_revision",
            "cleanup_lease_expires_at > clock_timestamp()",
            "cleanup_lease_deadline_at > clock_timestamp()",
        ):
            self.assertIn(predicate, body)
        self.assertIn("FOR UPDATE", body)

    def test_successful_cleanup_is_rejected_before_read_and_no_success_mutation_exists(self):
        body = self.function_body("finish_cleanup")
        self.assertIn("IF p_cleanup_succeeded THEN", body)
        self.assertIn("successful cleanup finalization requires authenticated provider evidence", body)
        self.assertLess(
            body.index("successful cleanup finalization requires authenticated provider evidence"),
            body.index("SELECT outcome_candidate, artifact_sha256"),
        )
        self.assertNotIn("SET state = candidate_status", body)
        self.assertNotIn("cleanup_succeeded = TRUE", body)
        self.assertIn("SET state = 'NEEDS_RECONCILIATION'", body)
        self.assertIn("cleanup_succeeded = FALSE", body)
        self.assertIn("candidate_status IS NULL", body)
        self.assertIn("artifact_sha256", body)
        self.assertIn("IS DISTINCT FROM", body)
        self.assertIn("IS DISTINCT FROM expected_artifact_sha256", body)
        self.assertIn("expected_artifact_sha256", body)
        self.assertIn("!~ '^[0-9a-f]{64}$' THEN", body)
        self.assertIn("RAISE EXCEPTION 'stored broker outcome candidate is malformed';", body)
        self.assertIn("cleanup_manual_review_required = TRUE", body)

    def test_runner_docs_match_disabled_cleanup_success_path(self):
        docs = (
            Path(__file__).resolve().parents[1]
            / "docs"
            / "isolated-generated-project-qa-runner.md"
        ).read_text(encoding="utf-8")
        self.assertIn("its success path is deliberately disabled", docs)
        self.assertIn("cannot currently produce a terminal", docs)
        self.assertIn("authenticated by a trusted adapter", docs)
        self.assertNotIn(
            "Only a confirmed cleanup result finalizes the candidate into its terminal QA state",
            docs,
        )

    def test_cleanup_failure_preserves_candidate_and_quarantines_job(self):
        body = self.function_body("finish_cleanup")
        self.assertNotIn("outcome_candidate = NULL", body)
        self.assertIn("'CLEANUP_UNCONFIRMED'", body)
        self.assertIn("cleanup_manual_review_required = TRUE", body)

    def test_function_acl_is_supervisor_only(self):
        self.assertIn("TO sandbox_broker_supervisor", self.sql)
        self.assertIn("FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker", self.sql)
        self.assertIn("REVOKE sandbox_broker_cleanup_owner FROM CURRENT_USER", self.sql)

    def test_outcome_function_acl_clears_legacy_grants_and_grant_options(self):
        self.assertIn("DO $acl_hardening$", self.sql)
        self.assertIn("REVOKE ALL ON FUNCTION public.%I(%s) FROM %I CASCADE", self.sql)
        self.assertIn("pg_catalog.aclexplode", self.sql)
        self.assertIn("REVOKE ALL ON FUNCTION public.%I(%s) FROM PUBLIC", self.sql)
        self.assertIn(
            "REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.%I(%s) FROM sandbox_broker_supervisor CASCADE",
            self.sql,
        )
        self.assertIn(
            "GRANT EXECUTE ON FUNCTION public.%I(%s) TO sandbox_broker_supervisor",
            self.sql,
        )
        self.assertIn("expected exactly two dedicated broker outcome functions", self.sql)
        self.assertIn("'text, text, text, bigint, text, text, boolean, boolean, boolean'", self.sql)
        self.assertIn("'text, text, text, bigint, boolean, text'", self.sql)

    def test_no_secret_or_production_configuration_fields(self):
        for forbidden in ("discord_token", "render_api_key", "groq_api_key", "gemini_api_key", "DATABASE_URL"):
            self.assertNotIn(forbidden.lower(), self.sql.lower())


    def test_worker_role_is_required_and_nologin(self):
        preflight = self.sql.split("DO $preflight$", 1)[1].split("$preflight$;", 1)[0]
        self.assertIn("rolname = 'sandbox_broker_worker'", preflight)
        self.assertIn("rolname = 'sandbox_broker_worker' AND rolcanlogin", preflight)
        self.assertIn("worker role must be NOLOGIN", preflight)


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