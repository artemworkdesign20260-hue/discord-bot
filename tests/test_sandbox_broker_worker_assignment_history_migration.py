import re
import unittest
from pathlib import Path


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "20270101l_sandbox_broker_worker_assignment_history.sql"
)


class SandboxBrokerWorkerAssignmentHistoryMigrationTests(unittest.TestCase):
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
        self.assertIn("sandbox_broker_assignment_owner must not participate in role memberships", self.sql)

    def test_history_is_unique_per_job_attempt_and_worker(self):
        table = self.sql.split(
            "CREATE TABLE IF NOT EXISTS public.sandbox_broker_worker_assignments",
            1,
        )[1].split(");", 1)[0]
        for field in (
            "job_id TEXT NOT NULL",
            "tenant_id TEXT NOT NULL",
            "attempt_count INTEGER NOT NULL",
            "worker_id TEXT NOT NULL UNIQUE",
            "lease_revision BIGINT NOT NULL",
            "artifact_sha256 CHAR(64) NOT NULL",
            "runner_image_digest CHAR(64) NOT NULL",
            "assigned_at TIMESTAMPTZ NOT NULL",
            "lease_deadline_at TIMESTAMPTZ NOT NULL",
            "PRIMARY KEY (job_id, attempt_count)",
            "REFERENCES public.sandbox_broker_jobs(job_id) ON DELETE RESTRICT",
        ):
            with self.subTest(field=field):
                self.assertIn(field, table)

    def test_history_table_is_insert_only_for_function_owner(self):
        self.assertIn(
            "GRANT INSERT ON public.sandbox_broker_worker_assignments",
            self.sql,
        )
        self.assertNotRegex(
            self.sql,
            r"GRANT\s+(?:ALL|[^;]*\bUPDATE\b|[^;]*\bDELETE\b)\s+ON\s+public\.sandbox_broker_worker_assignments",
        )
        self.assertIn(
            "FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE",
            self.sql,
        )

    def test_job_assignment_and_history_insert_are_one_transactional_function(self):
        body = self.sql.split("AS $assign_worker$", 1)[1].split("$assign_worker$;", 1)[0]
        update_pos = body.index("UPDATE public.sandbox_broker_jobs")
        insert_pos = body.index("INSERT INTO public.sandbox_broker_worker_assignments")
        self.assertLess(update_pos, insert_pos)
        self.assertIn("IF NOT FOUND THEN", body)
        self.assertIn("RETURN FALSE;", body)
        self.assertIn("RETURNING", body)
        self.assertIn("assigned_row.tenant_id", body)
        self.assertIn("assigned_row.attempt_count", body)
        self.assertIn("assigned_row.artifact_sha256", body)
        self.assertIn("assigned_row.lease_deadline_at", body)
        self.assertIn("RETURN TRUE;", body)

    def test_function_remains_supervisor_only_and_owned_by_nologin_role(self):
        self.assertIn("OWNER TO sandbox_broker_assignment_owner", self.sql)
        self.assertIn("GRANT sandbox_broker_assignment_owner TO CURRENT_USER", self.sql)
        self.assertIn("REVOKE sandbox_broker_assignment_owner FROM CURRENT_USER", self.sql)
        self.assertIn("AND NOT rolcanlogin", self.sql)
        self.assertIn("SET search_path = pg_catalog", self.sql)
        self.assertIn("TO sandbox_broker_supervisor", self.sql)
        self.assertIn("REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION", self.sql)
        self.assertIn("expected exactly one broker worker assignment function", self.sql)

    def test_assignment_history_is_protected_from_update_delete_and_truncate(self):
        self.assertIn(
            "sandbox_broker_reject_worker_assignment_history_mutation",
            self.sql,
        )
        self.assertIn(
            "BEFORE UPDATE OR DELETE ON public.sandbox_broker_worker_assignments",
            self.sql,
        )
        self.assertIn(
            "BEFORE TRUNCATE ON public.sandbox_broker_worker_assignments",
            self.sql,
        )
        self.assertIn(
            "worker assignment history is append-only",
            self.sql,
        )
        self.assertIn(
            "GRANT CREATE ON SCHEMA public TO sandbox_broker_assignment_owner",
            self.sql,
        )
        self.assertIn(
            "REVOKE CREATE ON SCHEMA public FROM sandbox_broker_assignment_owner",
            self.sql,
        )

    def test_assignment_function_owner_has_column_scoped_job_access(self):
        self.assertIn(
            "REVOKE ALL ON TABLE public.sandbox_broker_jobs\n"
            "    FROM sandbox_broker_assignment_owner",
            self.sql,
        )
        self.assertIn(
            "GRANT SELECT (",
            self.sql,
        )
        self.assertIn(
            "assigned_worker_id, assigned_attempt_count",
            self.sql,
        )
        self.assertIn(
            "GRANT UPDATE (",
            self.sql,
        )
        self.assertIn(
            "worker_assigned_at, updated_at",
            self.sql,
        )

    def test_runner_image_digest_is_not_misrepresented_as_isolation_proof(self):
        self.assertIn("identity, not an allowlist or proof of isolation", self.sql)
        self.assertIn("does not launch or attest a Worker", self.sql)
        self.assertNotIn("CREATE EXTENSION", self.sql)


if __name__ == "__main__":
    unittest.main()
