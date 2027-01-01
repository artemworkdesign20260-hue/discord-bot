import re
import unittest
from pathlib import Path


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "20261220f_sandbox_broker_supervisor_cleanup_claim.sql"
)


class SandboxBrokerCleanupMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = MIGRATION.read_text(encoding="utf-8")

    def test_cleanup_functions_are_defined_once(self):
        expected = {
            "sandbox_broker_claim_cleanup": 1,
            "sandbox_broker_heartbeat_cleanup": 1,
            "sandbox_broker_schedule_cleanup_retry": 1,
        }
        for function_name, count in expected.items():
            with self.subTest(function=function_name):
                self.assertEqual(
                    len(re.findall(
                        rf"CREATE OR REPLACE FUNCTION public\.{function_name}\s*\(",
                        self.sql,
                    )),
                    count,
                )

    def test_all_dollar_quoted_blocks_are_balanced(self):
        tags = re.findall(r"\$[A-Za-z_][A-Za-z0-9_]*\$", self.sql)
        counts = {tag: tags.count(tag) for tag in set(tags)}
        self.assertTrue(counts)
        self.assertTrue(all(count == 2 for count in counts.values()), counts)

    def test_migration_fails_before_mutation_without_broker_prerequisites(self):
        preflight = self.sql.split("$preflight$", 2)
        self.assertEqual(len(preflight), 3)
        self.assertLess(
            self.sql.index("DO $preflight$"),
            self.sql.index("ALTER TABLE public.sandbox_broker_jobs"),
        )
        self.assertIn("sandbox_broker_api", preflight[1])
        self.assertIn("sandbox_broker_worker", preflight[1])
        self.assertIn("sandbox_broker_supervisor", preflight[1])
        self.assertIn("to_regclass('public.sandbox_broker_jobs')", preflight[1])

    def test_cleanup_claim_returns_bounded_metadata_without_lease_secret(self):
        claim = self.sql.split("AS $claim_cleanup$", 2)[1].split("$claim_cleanup$;", 2)[0]
        for field in (
            "'job_id'",
            "'tenant_id'",
            "'outcome_candidate'",
            "'revision'",
            "'cleanup_attempt_count'",
            "'cleanup_revision'",
            "'cleanup_lease_expires_at'",
            "'cleanup_lease_deadline_at'",
        ):
            self.assertIn(field, claim)
        self.assertNotIn("'cleanup_lease_token_hash'", claim)
        self.assertNotIn("'discord_token'", claim)
        self.assertNotIn("'render_api_key'", claim)

    def test_cleanup_claim_uses_one_atomic_skip_locked_claim(self):
        claim = self.sql.split("AS $claim_cleanup$", 2)[1].split("$claim_cleanup$;", 2)[0]
        # One bounded quarantine batch and one due-job claim each use
        # row locks with SKIP LOCKED, avoiding unbounded waits between workers.
        self.assertEqual(claim.count("FOR UPDATE SKIP LOCKED"), 2)
        self.assertIn("cleanup_attempt_count < cleanup_attempt_limit", claim)
        self.assertIn("cleanup_lease_owner IS NOT NULL", claim)
        self.assertIn("cleanup_lease_expires_at <= clock_timestamp()", claim)
        self.assertIn("NEEDS_RECONCILIATION", claim)
        self.assertIn("CLEANUP_LEASE_EXPIRED_REQUIRES_RECONCILIATION", claim)
        self.assertIn("cleanup_revision = cleanup_revision + 1", claim)

    def test_expired_cleanup_quarantine_is_bounded_and_skips_locked_rows(self):
        claim = self.sql.split("AS $claim_cleanup$", 2)[1].split("$claim_cleanup$;", 2)[0]
        quarantine = claim.split("-- Jobs that exhausted attempts", 1)[0]
        self.assertIn("LIMIT 100", quarantine)
        self.assertIn("FOR UPDATE SKIP LOCKED", quarantine)
        self.assertIn("ORDER BY cleanup_lease_expires_at ASC, job_id ASC", quarantine)

    def test_expired_cleanup_lease_is_quarantined_not_reclaimed(self):
        claim = self.sql.split("AS $claim_cleanup$", 2)[1].split("$claim_cleanup$;", 2)[0]
        quarantine = claim.split("-- Jobs that exhausted attempts", 1)[0]
        self.assertIn("state = 'NEEDS_RECONCILIATION'", quarantine)
        self.assertIn("cleanup_lease_owner IS NOT NULL", quarantine)
        self.assertIn("cleanup_lease_expires_at <= clock_timestamp()", quarantine)
        self.assertIn("cleanup_manual_review_required = TRUE", quarantine)
        selection = claim.split("SELECT job_id\n    INTO selected_job", 1)[1]
        self.assertIn("cleanup_lease_owner IS NULL", selection)
        self.assertIn("cleanup_lease_expires_at IS NULL", selection)
        self.assertNotIn("cleanup_lease_expires_at <= clock_timestamp()", selection)

    def test_cleanup_functions_use_hardened_definer_context(self):
        for function_name in (
            "sandbox_broker_claim_cleanup",
            "sandbox_broker_heartbeat_cleanup",
            "sandbox_broker_schedule_cleanup_retry",
        ):
            with self.subTest(function=function_name):
                match = re.search(
                    rf"CREATE OR REPLACE FUNCTION public\.{function_name}\s*\(.*?\nAS \$[A-Za-z_][A-Za-z0-9_]*\$(.*?)\n\$[A-Za-z_][A-Za-z0-9_]*\$;",
                    self.sql,
                    re.DOTALL,
                )
                self.assertIsNotNone(match)
                header = self.sql[match.start():match.start(1)]
                self.assertIn("SECURITY DEFINER", header)
                self.assertIn("SET search_path = pg_catalog", header)

    def test_claim_skips_locked_jobs_and_excludes_live_leases(self):
        claim = self.sql.split("$claim_cleanup$", 2)[1]
        self.assertIn("FOR UPDATE SKIP LOCKED", claim)
        self.assertIn("cleanup_attempt_count < cleanup_attempt_limit", claim)
        self.assertIn("cleanup_lease_owner IS NULL", claim)
        self.assertIn("cleanup_lease_expires_at IS NULL", claim)
        self.assertNotIn("OR cleanup_lease_expires_at <= clock_timestamp()", claim)
        self.assertIn("cleanup_manual_review_required = FALSE", claim)

    def test_heartbeat_is_fenced_and_cannot_extend_past_deadline(self):
        heartbeat = self.sql.split("$heartbeat_cleanup$", 2)[1]
        self.assertIn("LEAST(", heartbeat)
        self.assertIn("cleanup_lease_deadline_at", heartbeat)
        self.assertIn("cleanup_lease_owner = p_supervisor_id", heartbeat)
        self.assertIn("cleanup_lease_token_hash = p_lease_token_hash", heartbeat)
        self.assertIn("cleanup_revision = p_expected_cleanup_revision", heartbeat)
        self.assertIn("cleanup_lease_deadline_at > clock_timestamp()", heartbeat)

    def test_retry_api_validates_shape_then_fails_closed_without_mutation(self):
        retry = self.sql.split("AS $schedule_cleanup_retry$", 2)[1].split("$schedule_cleanup_retry$;", 1)[0]
        self.assertIn("p_job_id", retry)
        self.assertIn("p_supervisor_id", retry)
        self.assertIn("p_lease_token_hash", retry)
        self.assertIn("p_expected_cleanup_revision", retry)
        self.assertIn("p_retry_at", retry)
        self.assertIn("p_error_code", retry)
        self.assertIn("automated cleanup retry is disabled", retry)
        self.assertIn("authenticated provider reconciliation evidence", retry)
        self.assertNotIn("UPDATE public.sandbox_broker_jobs", retry)
        self.assertNotIn("RETURN FOUND", retry)
        self.assertEqual(retry.count("RAISE EXCEPTION"), 2)

    def test_only_supervisor_can_execute_cleanup_functions(self):
        self.assertIn("TO sandbox_broker_supervisor", self.sql)
        self.assertIn("FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker", self.sql)

    def test_migration_is_atomic(self):
        statements = self.sql.strip().splitlines()
        self.assertEqual(statements[0], "BEGIN;")
        self.assertEqual(statements[-1], "COMMIT;")


    def test_supervisor_role_rejects_members_and_old_function_acl_is_cleared(self):
        preflight = self.sql.split("$preflight$", 2)[1]
        self.assertIn("sandbox broker API, worker, and supervisor roles must not participate in role memberships", preflight)
        self.assertIn("membership.roleid", preflight)
        self.assertIn("$acl_hardening$", self.sql)
        self.assertIn("REVOKE ALL ON FUNCTION public.%I(%s) FROM %I CASCADE", self.sql)
        self.assertIn("pg_catalog.aclexplode", self.sql)
        self.assertIn("REVOKE ALL ON FUNCTION public.%I(%s) FROM PUBLIC", self.sql)
        self.assertIn("REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION public.%I(%s) FROM sandbox_broker_supervisor CASCADE", self.sql)
        self.assertIn("GRANT EXECUTE ON FUNCTION public.%I(%s) TO sandbox_broker_supervisor", self.sql)
        self.assertIn("'text, text, integer'", self.sql)
        self.assertIn("'text, text, text, bigint, integer'", self.sql)
        self.assertIn("'text, text, text, bigint, timestamp with time zone, text'", self.sql)
        self.assertIn("expected exactly three dedicated broker cleanup functions", self.sql)
        self.assertIn("pg_catalog.oidvectortypes(procedure.proargtypes)", self.sql)
        self.assertNotIn("pg_get_function_identity_arguments", self.sql)

    def test_supervisor_and_cleanup_owner_are_membership_isolated(self):
        preflight = self.sql.split("$preflight$", 2)[1]
        self.assertIn("sandbox broker API, worker, and supervisor roles must not have elevated attributes", preflight)
        self.assertIn("role.rolreplication", preflight)
        self.assertIn("sandbox broker API, worker, and supervisor roles must not participate in role memberships", preflight)
        owner_check = self.sql.split("$owner_membership$", 2)[1]
        self.assertIn("membership.roleid", owner_check)
        self.assertIn("membership.member", owner_check)
        self.assertIn("sandbox_broker_cleanup_owner must not participate in role memberships", owner_check)

    def test_lease_deadlines_use_wall_clock_not_transaction_start_time(self):
        for tag in ("claim_cleanup", "heartbeat_cleanup", "schedule_cleanup_retry"):
            with self.subTest(function=tag):
                body = self.sql.split(f"AS ${tag}$", 2)[1].split(f"${tag}$;", 2)[0]
                self.assertIn("clock_timestamp()", body)
                self.assertNotRegex(body, r"\bnow\s*\(")

    def test_preflight_rejects_rls_until_cleanup_policy_is_reviewed(self):
        preflight = self.sql.split("$preflight$", 2)[1]
        self.assertIn("pg_catalog.pg_class", preflight)
        self.assertIn("relation.relrowsecurity", preflight)
        self.assertIn("sandbox_broker_jobs has row-level security enabled", preflight)
        self.assertLess(
            self.sql.index("DO $preflight$"),
            self.sql.index("ALTER TABLE public.sandbox_broker_jobs"),
        )

    def test_all_broker_runtime_roles_reject_privileges_and_memberships(self):
        preflight = self.sql.split("DO $preflight$", 1)[1].split("$preflight$;", 1)[0]
        for role in ("sandbox_broker_api", "sandbox_broker_worker", "sandbox_broker_supervisor"):
            with self.subTest(role=role):
                self.assertIn(role, preflight)
        self.assertIn("pg_catalog.pg_auth_members", preflight)
        self.assertIn("must not have elevated attributes", preflight)
        self.assertIn("must not participate in role memberships", preflight)

    def test_cleanup_migration_reasserts_no_direct_runtime_table_access(self):
        self.assertIn("REVOKE ALL ON TABLE public.sandbox_broker_jobs", self.sql)
        revoke = self.sql.split("REVOKE ALL ON TABLE public.sandbox_broker_jobs", 1)[1].split(";", 1)[0]
        for role in ("PUBLIC", "sandbox_broker_api", "sandbox_broker_worker", "sandbox_broker_supervisor"):
            with self.subTest(role=role):
                self.assertIn(role, revoke)

    def test_cleanup_owner_membership_is_temporary_for_function_ownership(self):
        grant = self.sql.index("GRANT sandbox_broker_cleanup_owner TO CURRENT_USER")
        first_owner_change = self.sql.index("OWNER TO sandbox_broker_cleanup_owner")
        last_owner_change = self.sql.rindex("OWNER TO sandbox_broker_cleanup_owner")
        revoke = self.sql.index("REVOKE sandbox_broker_cleanup_owner FROM CURRENT_USER")
        self.assertLess(grant, first_owner_change)
        self.assertLess(last_owner_change, revoke)
        self.assertLess(revoke, self.sql.index("COMMIT;"))

    def test_cleanup_attempt_count_cannot_exceed_its_limit(self):
        self.assertIn("cleanup_attempt_count <= cleanup_attempt_limit", self.sql)
        self.assertIn("sandbox_broker_jobs_cleanup_attempts_bounded_check", self.sql)

    def test_cleanup_function_owner_rejects_role_members(self):
        self.assertIn("pg_catalog.pg_auth_members", self.sql)
        self.assertIn("membership.roleid", self.sql)
        self.assertIn("sandbox_broker_cleanup_owner must not participate in role memberships", self.sql)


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
