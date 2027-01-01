import re
import unittest
from pathlib import Path


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "20270101n_sandbox_broker_runner_image_allowlist.sql"
)


class SandboxBrokerRunnerImageAllowlistMigrationTests(unittest.TestCase):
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
        self.assertIn("sandbox_broker_jobs", self.sql)
        self.assertIn("sandbox_broker_worker_assignments", self.sql)

    def test_runtime_role_isolation_is_revalidated_at_migration_time(self):
        preflight = self.sql.split("DO $preflight$", 1)[1].split("$preflight$;", 1)[0]
        for role in ("sandbox_broker_api", "sandbox_broker_worker", "sandbox_broker_supervisor"):
            self.assertIn(role, preflight)
        self.assertIn("dedicated broker runtime roles are required", preflight)
        self.assertIn("sandbox_broker_worker' AND rolcanlogin", preflight)
        self.assertIn("pg_catalog.pg_auth_members", preflight)
        self.assertIn("member_role.oid IN (membership.roleid, membership.member)", preflight)
        self.assertIn("broker runtime roles must not participate in role memberships", preflight)

    def test_allowlist_is_scoped_to_platform_profile_and_digest(self):
        table = self.sql.split(
            "CREATE TABLE IF NOT EXISTS public.sandbox_broker_runner_image_allowlist",
            1,
        )[1].split(");", 1)[0]
        self.assertIn("platform TEXT NOT NULL CHECK (platform = 'Discord')", table)
        self.assertIn("qa_profile TEXT NOT NULL CHECK (qa_profile = 'discord-offline-v1')", table)
        self.assertIn("image_digest CHAR(64) NOT NULL CHECK (image_digest ~ '^[0-9a-f]{64}$')", table)
        self.assertIn("revoked_at TIMESTAMPTZ", table)
        self.assertIn("PRIMARY KEY (platform, qa_profile, image_digest)", table)

    def test_allowlist_has_separate_nologin_owner_and_runtime_roles_cannot_read(self):
        self.assertIn("sandbox_broker_runner_image_owner NOLOGIN", self.sql)
        self.assertIn("runner image allowlist owner role has unsafe attributes", self.sql)
        self.assertIn("must not participate in role memberships", self.sql)
        self.assertIn("OWNER TO sandbox_broker_runner_image_owner", self.sql)
        self.assertIn(
            "GRANT CREATE ON SCHEMA public TO sandbox_broker_assignment_owner",
            self.sql,
        )
        self.assertIn(
            "REVOKE CREATE ON SCHEMA public FROM sandbox_broker_assignment_owner",
            self.sql,
        )
        self.assertIn(
            "sandbox_broker_runner_image_is_approved_for_assignment",
            self.sql,
        )
        self.assertNotIn(
            "GRANT SELECT ON public.sandbox_broker_runner_image_allowlist",
            self.sql,
        )
        self.assertNotIn(
            "GRANT UPDATE (revoked_at) ON public.sandbox_broker_runner_image_allowlist",
            self.sql,
        )
        self.assertIn(
            "FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE",
            self.sql,
        )
        self.assertIn("REVOKE sandbox_broker_runner_image_owner FROM CURRENT_USER", self.sql)

    def test_trigger_checks_allowlist_on_assignment_and_identity_mutation(self):
        match = re.search(
            r"CREATE OR REPLACE FUNCTION public\.sandbox_broker_enforce_runner_image_allowlist\(\).*?AS \$enforce_runner_image\$",
            self.sql,
            re.DOTALL,
        )
        self.assertIsNotNone(match)
        header = match.group(0)
        self.assertIn("SECURITY DEFINER", header)
        self.assertIn("SET search_path = pg_catalog", header)
        body = self.sql.split("AS $enforce_runner_image$", 1)[1].split("$enforce_runner_image$;", 1)[0]
        for predicate in (
            "OLD.assigned_worker_id IS NOT NULL",
            "NEW.assigned_worker_id IS NULL",
            "NEW.assigned_attempt_count IS DISTINCT FROM OLD.assigned_attempt_count",
            "NEW.assigned_worker_id IS NOT DISTINCT FROM OLD.assigned_worker_id",
            "NEW.assigned_attempt_count IS DISTINCT FROM NEW.attempt_count",
            "NEW.assigned_worker_id IS NOT NULL",
            "NEW.assigned_worker_id IS DISTINCT FROM OLD.assigned_worker_id",
            "NEW.runner_image_digest IS DISTINCT FROM OLD.runner_image_digest",
            "NEW.platform IS DISTINCT FROM OLD.platform",
            "NEW.qa_profile IS DISTINCT FROM OLD.qa_profile",
            "IF NOT public.sandbox_broker_runner_image_is_approved_for_assignment(",
        ):
            with self.subTest(predicate=predicate):
                self.assertIn(predicate, body)
        lock_helper = self.sql.split(
            "CREATE OR REPLACE FUNCTION public.sandbox_broker_runner_image_is_approved_for_assignment",
            1,
        )[1].split("$approved_image_lock$;", 1)[0]
        for predicate in (
            "revoked_at IS NULL",
            "approved_at <= clock_timestamp()",
            "FOR SHARE",
            "RETURN FOUND",
        ):
            with self.subTest(lock_predicate=predicate):
                self.assertIn(predicate, lock_helper)
        self.assertIn("BEFORE UPDATE", self.sql)
        self.assertIn("ON public.sandbox_broker_jobs", self.sql)

    def test_launch_gate_rechecks_live_assignment_and_revocation(self):
        self.assertIn("sandbox_broker_worker_launch_is_authorized", self.sql)
        self.assertIn("SECURITY DEFINER", self.sql)
        self.assertIn("job.lease_token_hash = p_lease_token_hash", self.sql)
        self.assertIn("job.assigned_worker_id = p_worker_id", self.sql)
        self.assertIn("job.assigned_attempt_count = p_expected_attempt_count", self.sql)
        self.assertIn("sandbox_broker_runner_image_is_approved_for_assignment", self.sql)
        self.assertIn("job.lease_expires_at > clock_timestamp()", self.sql)
        self.assertIn("job.lease_deadline_at > clock_timestamp()", self.sql)
        self.assertIn("TO sandbox_broker_supervisor", self.sql)

    def test_assignment_owner_uses_locked_definer_predicate_without_allowlist_dml(self):
        helper = self.sql.split(
            "CREATE OR REPLACE FUNCTION public.sandbox_broker_runner_image_is_approved_for_assignment",
            1,
        )[1].split("$approved_image_lock$;", 1)[0]
        self.assertIn("SECURITY DEFINER", helper)
        self.assertIn("SET search_path = pg_catalog", helper)
        self.assertIn("FOR SHARE", helper)
        self.assertIn("approved.revoked_at", helper)
        self.assertIn("OWNER TO sandbox_broker_runner_image_owner", self.sql)
        self.assertIn(
            "TO sandbox_broker_assignment_owner",
            self.sql.split(
                "GRANT EXECUTE ON FUNCTION public.sandbox_broker_runner_image_is_approved_for_assignment",
                1,
            )[1].split(";", 1)[0],
        )
        self.assertIn(
            "public.sandbox_broker_runner_image_is_approved_for_assignment(",
            self.sql,
        )
        launch = self.sql.split(
            "CREATE OR REPLACE FUNCTION public.sandbox_broker_worker_launch_is_authorized",
            1,
        )[1].split("$worker_launch_authorized$;", 1)[0]
        self.assertIn("sandbox_broker_runner_image_is_approved_for_assignment", launch)
        self.assertNotIn("JOIN public.sandbox_broker_runner_image_allowlist", launch)

    def test_digest_is_admission_identity_not_isolation_evidence(self):
        self.assertIn("does not prove isolation", self.sql)
        self.assertNotIn("CREATE EXTENSION", self.sql)


if __name__ == "__main__":
    unittest.main()
