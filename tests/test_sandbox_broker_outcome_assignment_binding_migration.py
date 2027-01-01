import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "migrations" / "20270101p_sandbox_broker_outcome_assignment_binding.sql"


class SandboxBrokerOutcomeAssignmentBindingMigrationTests(unittest.TestCase):
    def test_outcome_requires_exact_current_assignment(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("job.assigned_worker_id IS NOT NULL", sql)
        self.assertIn("job.assigned_attempt_count = job.attempt_count", sql)
        self.assertIn("assignment.job_id = job.job_id", sql)
        self.assertIn("assignment.attempt_count = job.attempt_count", sql)
        self.assertIn("assignment.worker_id = job.assigned_worker_id", sql)
        self.assertIn("assignment.lease_revision = p_expected_revision", sql)
        self.assertIn("assignment.tenant_id = job.tenant_id", sql)
        self.assertIn("assignment.artifact_sha256 = job.artifact_sha256", sql)
        self.assertIn("assignment.runner_image_digest = job.runner_image_digest", sql)
        self.assertIn("assignment.lease_deadline_at = job.lease_deadline_at", sql)
        self.assertIn("assignment.assigned_at = job.worker_assigned_at", sql)
        self.assertIn("AND EXISTS (", sql)

    def test_assignment_ledger_access_is_read_only_and_narrow(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("GRANT SELECT ON TABLE public.sandbox_broker_worker_assignments", sql)
        self.assertIn("TO sandbox_broker_cleanup_owner", sql)
        self.assertIn("FROM PUBLIC, sandbox_broker_api, sandbox_broker_worker, sandbox_broker_supervisor CASCADE", sql)
        self.assertIn("OWNER TO sandbox_broker_cleanup_owner", sql)
        self.assertIn("TO sandbox_broker_supervisor", sql)

    def test_passed_claim_is_rejected_without_authenticated_worker_receipt(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("IF p_result_status = 'PASSED' THEN", sql)
        self.assertIn(
            "PASSED outcome requires authenticated Worker receipt integration",
            sql,
        )
        self.assertIn("USING ERRCODE = '55000'", sql)

    def test_outcome_still_requires_live_fenced_execution_lease(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        for predicate in (
            "job.state = 'RUNNING'",
            "job.lease_owner = p_supervisor_id",
            "job.lease_token_hash = p_lease_token_hash",
            "job.revision = p_expected_revision",
            "job.lease_expires_at > clock_timestamp()",
            "job.lease_deadline_at > clock_timestamp()",
        ):
            self.assertIn(predicate, sql)


if __name__ == "__main__":
    unittest.main()
