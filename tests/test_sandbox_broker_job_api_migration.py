import re
import unittest
from pathlib import Path


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "20261220g_sandbox_broker_job_api.sql"
)


class SandboxBrokerJobApiMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = MIGRATION.read_text(encoding="utf-8")

    def test_migration_is_atomic_and_requires_base_schema(self):
        lines = [line.strip() for line in self.sql.splitlines() if line.strip()]
        self.assertEqual(lines[0], "BEGIN;")
        self.assertEqual(lines[-1], "COMMIT;")
        self.assertLess(self.sql.index("DO $preflight$"), self.sql.index("CREATE OR REPLACE FUNCTION"))
        self.assertIn("sandbox_broker_jobs base table is required", self.sql)

    def test_all_functions_are_security_definer_with_fixed_search_path(self):
        for name in (
            "sandbox_broker_enqueue_job",
            "sandbox_broker_claim_job",
            "sandbox_broker_heartbeat_job",
        ):
            with self.subTest(function=name):
                match = re.search(
                    rf"CREATE OR REPLACE FUNCTION public\.{name}\(.*?AS \$[a-z_]+\$",
                    self.sql,
                    re.DOTALL,
                )
                self.assertIsNotNone(match)
                header = match.group(0)
                self.assertIn("SECURITY DEFINER", header)
                self.assertIn("SET search_path = pg_catalog", header)

    def test_enqueue_is_idempotent_and_rejects_conflicting_reuse(self):
        enqueue = self.sql.split("AS $enqueue$", 1)[1].split("$enqueue$;", 1)[0]
        self.assertIn("ON CONFLICT (idempotency_key) DO NOTHING", enqueue)
        self.assertIn("idempotency key conflicts with a different QA submission", enqueue)
        self.assertIn("p_deadline_seconds NOT BETWEEN 30 AND 900", enqueue)
        self.assertIn("p_attempt_limit NOT BETWEEN 1 AND 3", enqueue)
        self.assertIn("deadline_seconds <> p_deadline_seconds", enqueue)
        self.assertIn("existing_job.platform <> 'Discord'", enqueue)
        self.assertIn("existing_job.qa_profile <> 'discord-offline-v1'", enqueue)
        self.assertIn("deadline_seconds, deadline_at, attempt_limit", enqueue)
        self.assertIn("cannot add deadline_seconds while broker jobs already exist", self.sql)
        self.assertIn("ADD COLUMN IF NOT EXISTS deadline_seconds INTEGER NOT NULL DEFAULT 300", self.sql)
        self.assertLess(self.sql.index("DO $deadline_column$"), self.sql.index("ALTER TABLE public.sandbox_broker_jobs"))
        self.assertIn("AND EXISTS (SELECT 1 FROM public.sandbox_broker_jobs)", self.sql)
        self.assertIn("artifact_ref", enqueue)
        self.assertIn("COALESCE(p_tenant_id, '')", enqueue)
        self.assertIn("existing_job.tenant_id <> p_tenant_id", enqueue)
        self.assertIn("tenant_id <> p_tenant_id", enqueue)

    def test_concurrent_idempotency_race_reloads_all_compared_fields(self):
        enqueue = self.sql.split("AS $enqueue$", 1)[1].split("$enqueue$;", 1)[0]
        race_path = enqueue.split("ON CONFLICT (idempotency_key) DO NOTHING", 1)[1]
        race_select = race_path.split("INTO existing_job", 1)[0]
        for field in ("job_id", "tenant_id", "artifact_sha256", "platform",
                      "qa_profile", "deadline_seconds", "attempt_limit"):
            with self.subTest(field=field):
                self.assertIn(field, race_select)

    def test_claim_is_atomic_and_excludes_expired_or_exhausted_jobs(self):
        claim = self.sql.split("AS $claim$", 1)[1].split("$claim$;", 1)[0]
        self.assertIn("FOR UPDATE SKIP LOCKED", claim)
        self.assertIn("deadline_at > clock_timestamp()", claim)
        self.assertIn("attempt_count < attempt_limit", claim)
        self.assertIn("lease_token_hash = p_lease_token_hash", claim)
        self.assertIn("revision = revision + 1", claim)

    def test_expired_running_jobs_are_quarantined_before_any_new_claim(self):
        claim = self.sql.split("AS $claim$", 1)[1].split("$claim$;", 1)[0]
        quarantine = claim.index("state = 'NEEDS_RECONCILIATION'")
        next_claim = claim.index("SELECT job_id INTO selected_job")
        self.assertLess(quarantine, next_claim)
        quarantine_block = claim[claim.rfind("UPDATE public.sandbox_broker_jobs", 0, quarantine):next_claim]
        self.assertIn("WHERE state = 'RUNNING'", quarantine_block)
        self.assertIn("lease_expires_at <= clock_timestamp()", quarantine_block)
        self.assertIn("lease_deadline_at <= clock_timestamp()", quarantine_block)
        self.assertIn("lease_owner = NULL", quarantine_block)
        self.assertIn("lease_token_hash = NULL", quarantine_block)
        self.assertIn("lease_expires_at = NULL", quarantine_block)
        self.assertIn("lease_deadline_at = NULL", quarantine_block)
        self.assertIn("revision = revision + 1", quarantine_block)
        self.assertIn("EXECUTION_LEASE_EXPIRED_REQUIRES_RECONCILIATION", quarantine_block)
        self.assertNotIn("SET state = 'QUEUED'", quarantine_block)

    def test_runner_docs_describe_expired_lease_quarantine_not_recovery(self):
        docs = (
            Path(__file__).resolve().parents[1]
            / "docs"
            / "isolated-generated-project-qa-runner.md"
        ).read_text(encoding="utf-8")
        self.assertIn("moves the job to `NEEDS_RECONCILIATION`", docs)
        self.assertIn("It never requeues the expired execution", docs)
        self.assertIn("does not stop or destroy the old process/container", docs)
        self.assertNotIn(
            "does not yet expose a fenced completion/failure/finalization operation",
            docs,
        )

    def test_heartbeat_is_fenced_and_bounded_by_absolute_deadline(self):
        heartbeat = self.sql.split("AS $heartbeat$", 1)[1].split("$heartbeat$;", 1)[0]
        self.assertIn("lease_owner = p_supervisor_id", heartbeat)
        self.assertIn("lease_token_hash = p_lease_token_hash", heartbeat)
        self.assertIn("revision = p_expected_revision", heartbeat)
        self.assertIn("lease_expires_at > clock_timestamp()", heartbeat)
        self.assertIn("lease_deadline_at > clock_timestamp()", heartbeat)
        self.assertIn("LEAST(", heartbeat)

    def test_worker_has_no_execute_grants_and_api_roles_are_separated(self):
        self.assertIn("TO sandbox_broker_api", self.sql)
        self.assertIn("TO sandbox_broker_supervisor", self.sql)
        self.assertIn("FROM PUBLIC, sandbox_broker_worker", self.sql)
        self.assertIn("worker has no DB access", self.sql)

    def test_all_broker_runtime_roles_are_required_unprivileged_and_membership_isolated(self):
        preflight = self.sql.split("DO $preflight$", 1)[1].split("$preflight$;", 1)[0]
        for role in ("sandbox_broker_api", "sandbox_broker_worker", "sandbox_broker_supervisor"):
            with self.subTest(role=role):
                self.assertIn(role, preflight)
        self.assertIn("must exist before this migration", preflight)
        self.assertIn("rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls OR rolreplication", preflight)
        self.assertIn("pg_catalog.pg_auth_members", preflight)
        self.assertIn("must not participate in role memberships", preflight)

    def test_dedicated_function_owner_is_non_login_and_membership_isolated(self):
        self.assertIn("CREATE ROLE sandbox_broker_job_api_owner NOLOGIN", self.sql)
        self.assertIn("sandbox_broker_job_api_owner must not participate in role memberships", self.sql)
        self.assertIn("REVOKE sandbox_broker_job_api_owner FROM CURRENT_USER", self.sql)

    def test_function_owner_and_execute_acl_are_narrowly_scoped(self):
        self.assertIn("ALTER ROLE sandbox_broker_job_api_owner", self.sql)
        self.assertIn("NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS", self.sql)
        self.assertIn("GRANT SELECT, INSERT, UPDATE ON public.sandbox_broker_jobs", self.sql)
        self.assertNotIn("GRANT DELETE ON public.sandbox_broker_jobs", self.sql)
        self.assertIn("ALTER FUNCTION public.sandbox_broker_enqueue_job(TEXT, TEXT, TEXT, INTEGER, INTEGER)", self.sql)
        self.assertIn("ALTER FUNCTION public.sandbox_broker_claim_job(TEXT, TEXT, INTEGER)", self.sql)
        self.assertIn("ALTER FUNCTION public.sandbox_broker_heartbeat_job(TEXT, TEXT, TEXT, BIGINT, INTEGER)", self.sql)
        self.assertIn("FROM PUBLIC, sandbox_broker_worker, sandbox_broker_supervisor", self.sql)
        self.assertIn("FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker", self.sql)
        self.assertIn("REVOKE CREATE ON SCHEMA public FROM sandbox_broker_job_api_owner", self.sql)

    def test_existing_function_acl_is_restricted_to_each_intended_role(self):
        self.assertIn("CREATE OR REPLACE preserves an existing function ACL", self.sql)
        self.assertIn("DO $acl_hardening$", self.sql)
        self.assertIn("REVOKE ALL ON FUNCTION public.%I(%s) FROM %I CASCADE", self.sql)
        self.assertIn("pg_catalog.aclexplode", self.sql)
        self.assertIn("privilege.grantee NOT IN", self.sql)
        self.assertIn("function_record.proowner", self.sql)
        self.assertIn("function_record.allowed_role_oid", self.sql)
        self.assertIn("REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION", self.sql)
        self.assertIn("FROM %I CASCADE", self.sql)
        self.assertIn("sandbox_broker_enqueue_job' THEN 'sandbox_broker_api'", self.sql)
        self.assertIn("sandbox_broker_claim_job' THEN 'sandbox_broker_supervisor'", self.sql)
        self.assertIn("sandbox_broker_heartbeat_job' THEN 'sandbox_broker_supervisor'", self.sql)
        self.assertIn("expected exactly three dedicated broker job functions", self.sql)

    def test_rls_is_fail_closed_until_function_policy_is_reviewed(self):
        self.assertIn("relation.relrowsecurity", self.sql)
        self.assertIn("broker jobs RLS requires a separately reviewed function policy", self.sql)

    def test_only_enqueue_claim_and_heartbeat_are_exposed(self):
        for function in (
            "sandbox_broker_enqueue_job",
            "sandbox_broker_claim_job",
            "sandbox_broker_heartbeat_job",
        ):
            self.assertIn(f"FUNCTION public.{function}", self.sql)
        for not_yet_implemented in (
            "sandbox_broker_complete_job",
            "sandbox_broker_fail_job",
            "sandbox_broker_release_job",
            "sandbox_broker_finalize_job",
        ):
            self.assertNotIn(f"FUNCTION public.{not_yet_implemented}", self.sql)

    def test_api_migration_reasserts_no_direct_runtime_table_access(self):
        self.assertIn("REVOKE ALL ON TABLE public.sandbox_broker_jobs", self.sql)
        revoke = self.sql.split("REVOKE ALL ON TABLE public.sandbox_broker_jobs", 1)[1].split(";", 1)[0]
        for role in ("PUBLIC", "sandbox_broker_api", "sandbox_broker_worker", "sandbox_broker_supervisor"):
            with self.subTest(role=role):
                self.assertIn(role, revoke)

    def test_no_production_or_secret_fields_are_introduced(self):
        for forbidden in (
            "discord_token", "render_api_key", "github_token",
            "groq_api_key", "gemini_api_key", "DATABASE_URL",
        ):
            self.assertNotIn(forbidden.lower(), self.sql.lower())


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
