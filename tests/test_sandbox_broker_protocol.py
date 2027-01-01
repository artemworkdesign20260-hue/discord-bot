import copy
import unittest

from sandbox_broker_protocol import QAJobSubmission, QATerminalResult


class SandboxBrokerProtocolTests(unittest.TestCase):
    def setUp(self):
        self.digest = "a" * 64
        self.submission = {
            "idempotency_key": "qa-order-123456789",
            "artifact_ref": f"sha256:{self.digest}",
            "artifact_sha256": self.digest,
            "platform": "Discord",
            "qa_profile": "discord-offline-v1",
            "deadline_seconds": 300,
            "max_attempts": 2,
        }

    def test_valid_submission_round_trips(self):
        parsed = QAJobSubmission.from_mapping(self.submission)
        self.assertEqual(parsed.to_mapping(), self.submission)

    def test_submission_rejects_secret_or_unknown_fields(self):
        value = dict(self.submission, discord_token="never-allowed")
        with self.assertRaisesRegex(ValueError, "unsupported fields"):
            QAJobSubmission.from_mapping(value)

    def test_submission_rejects_mutable_or_remote_artifact_reference(self):
        for artifact_ref in (
            "https://example.invalid/artifact.zip",
            None,
            123,
            ["sha256:" + self.digest],
        ):
            with self.subTest(artifact_ref=artifact_ref):
                value = dict(self.submission, artifact_ref=artifact_ref)
                with self.assertRaisesRegex(ValueError, "immutable digest"):
                    QAJobSubmission.from_mapping(value)

    def test_submission_rejects_non_string_platform_and_profile(self):
        for field, invalid in (
            ("platform", 123),
            ("qa_profile", ["discord-offline-v1"]),
        ):
            with self.subTest(field=field):
                value = dict(self.submission, **{field: invalid})
                with self.assertRaisesRegex(ValueError, "platform or profile"):
                    QAJobSubmission.from_mapping(value)

    def test_submission_rejects_boolean_deadline(self):
        value = dict(self.submission, deadline_seconds=True)
        with self.assertRaisesRegex(ValueError, "deadline"):
            QAJobSubmission.from_mapping(value)

    def test_submission_rejects_unbounded_attempts(self):
        value = dict(self.submission, max_attempts=99)
        with self.assertRaisesRegex(ValueError, "max attempts"):
            QAJobSubmission.from_mapping(value)

    def test_direct_submission_construction_cannot_bypass_validation(self):
        invalid_values = (
            {"artifact_ref": "https://example.invalid/artifact.zip"},
            {"deadline_seconds": True},
            {"max_attempts": False},
            {"platform": "Telegram"},
            {"idempotency_key": "short"},
        )
        for overrides in invalid_values:
            with self.subTest(overrides=overrides):
                value = dict(self.submission)
                value.update(overrides)
                with self.assertRaises(ValueError):
                    QAJobSubmission(**value)

    def valid_result(self):
        return {
            "job_id": "qa-job-123",
            "status": "PASSED",
            "artifact_sha256": self.digest,
            "qa_profile": "discord-offline-v1",
            "worker_isolation_confirmed": True,
            "checks_passed": True,
            "health_check_passed": True,
            "cleanup_succeeded": True,
        }

    def test_valid_terminal_result_round_trips(self):
        value = self.valid_result()
        self.assertEqual(QATerminalResult.from_mapping(value).to_mapping(), value)

    def test_direct_terminal_result_construction_cannot_bypass_validation(self):
        with self.assertRaisesRegex(ValueError, "must be boolean"):
            QATerminalResult(
                job_id="qa-job-123",
                status="PASSED",
                artifact_sha256=self.digest,
                qa_profile="discord-offline-v1",
                worker_isolation_confirmed=True,
                checks_passed=True,
                health_check_passed=True,
                cleanup_succeeded=1,
            )
        with self.assertRaisesRegex(ValueError, "PASSED requires cleanup_succeeded"):
            QATerminalResult(
                job_id="qa-job-123",
                status="PASSED",
                artifact_sha256=self.digest,
                qa_profile="discord-offline-v1",
                worker_isolation_confirmed=True,
                checks_passed=True,
                health_check_passed=True,
                cleanup_succeeded=False,
            )

    def test_pass_requires_isolation_checks_health_and_cleanup(self):
        for field in (
            "worker_isolation_confirmed", "checks_passed",
            "health_check_passed", "cleanup_succeeded",
        ):
            with self.subTest(field=field):
                value = self.valid_result()
                value[field] = False
                with self.assertRaises(ValueError):
                    QATerminalResult.from_mapping(value)

    def test_result_rejects_secret_or_unknown_fields(self):
        value = dict(self.valid_result(), render_api_key="not-allowed")
        with self.assertRaisesRegex(ValueError, "unsupported fields"):
            QATerminalResult.from_mapping(value)

    def test_result_rejects_unknown_terminal_state(self):
        value = dict(self.valid_result(), status="CLEANUP_PENDING")
        with self.assertRaisesRegex(ValueError, "terminal state"):
            QATerminalResult.from_mapping(value)

    def test_result_rejects_non_string_profile(self):
        for invalid in (None, 123, ["discord-offline-v1"]):
            with self.subTest(profile=invalid):
                value = dict(self.valid_result(), qa_profile=invalid)
                with self.assertRaisesRegex(ValueError, "profile is unsupported"):
                    QATerminalResult.from_mapping(value)

    def test_failure_result_can_report_cleanup_failure(self):
        value = dict(
            self.valid_result(),
            status="INFRA_ERROR",
            worker_isolation_confirmed=False,
            checks_passed=False,
            health_check_passed=False,
            cleanup_succeeded=False,
        )
        parsed = QATerminalResult.from_mapping(value)
        self.assertEqual(parsed.to_mapping(), value)

    def test_passed_result_rejects_missing_cleanup_proof(self):
        value = dict(self.valid_result(), cleanup_succeeded=False)
        with self.assertRaisesRegex(ValueError, "PASSED requires cleanup_succeeded"):
            QATerminalResult.from_mapping(value)


if __name__ == "__main__":
    unittest.main()
