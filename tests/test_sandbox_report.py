import base64
import json
import unittest
from datetime import datetime, timezone

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from sandbox_report import (
    SandboxReportError,
    _canonical_payload,
    verify_sandbox_report,
)


NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
PROJECT_DIGEST = "a" * 64
CRITERIA_DIGEST = "b" * 64
JOB_ID = "job-123"


class SandboxReportVerificationTests(unittest.TestCase):
    def setUp(self):
        self.private_key = Ed25519PrivateKey.generate()
        self.public_key = self.private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        self.trusted_keys = {"broker-key-1": self.public_key}

    def valid_report(self):
        return {
            "schema_version": 1,
            "report_id": "report-123",
            "job_id": JOB_ID,
            "project_digest": PROJECT_DIGEST,
            "criteria_digest": CRITERIA_DIGEST,
            "harness_version": "harness-1",
            "harness_digest": "d" * 64,
            "broker_version": "broker-1",
            "resource_profile_version": "discord-small-v1",
            "status": "PASS",
            "criteria": [{
                "criterion_id": "AC-01",
                "status": "PASS",
                "assertions": [{
                    "assertion_id": "AC-01-positive",
                    "status": "PASS",
                    "summary": "Expected response and side effect were observed.",
                }],
            }],
            "resource_usage": {
                "cpu_seconds": 2,
                "process_count": 8,
                "peak_memory_bytes": 64 * 1024 * 1024,
                "disk_bytes": 1024 * 1024,
                "stdout_stderr_bytes": 4096,
                "cleanup_confirmed": True,
                "vm_destroyed": True,
                "exit_code": 0,
            },
            "started_at": "2026-12-20T11:59:30Z",
            "finished_at": "2026-12-20T11:59:40Z",
            "issued_at": "2026-12-20T11:59:45Z",
            "expires_at": "2026-12-20T12:04:45Z",
            "key_id": "broker-key-1",
            "signature_algorithm": "Ed25519",
            "broker_signature": "",
        }

    def signed(self, report):
        report["broker_signature"] = base64.b64encode(
            self.private_key.sign(_canonical_payload(report))
        ).decode("ascii")
        return json.dumps(report, ensure_ascii=False)

    def verify(self, raw):
        return verify_sandbox_report(
            raw,
            trusted_keys=self.trusted_keys,
            expected_job_id=JOB_ID,
            expected_project_digest=PROJECT_DIGEST,
            expected_criteria_digest=CRITERIA_DIGEST,
            expected_harness_version="harness-1",
            expected_harness_digest="d" * 64,
            expected_resource_profile_version="discord-small-v1",
            expected_criterion_ids=["AC-01"],
            now=NOW,
        )

    def test_boolean_policy_limit_is_rejected(self):
        raw = self.signed(self.valid_report())
        with self.assertRaises(SandboxReportError):
            verify_sandbox_report(
                raw,
                trusted_keys=self.trusted_keys,
                expected_job_id=JOB_ID,
                expected_project_digest=PROJECT_DIGEST,
                expected_criteria_digest=CRITERIA_DIGEST,
                expected_harness_version="harness-1",
                expected_harness_digest="d" * 64,
                expected_resource_profile_version="discord-small-v1",
                expected_criterion_ids=["AC-01"],
                now=NOW,
                max_wall_seconds=True,
            )

    def test_policy_limit_above_hard_ceiling_is_rejected(self):
        raw = self.signed(self.valid_report())
        with self.assertRaises(SandboxReportError):
            verify_sandbox_report(
                raw,
                trusted_keys=self.trusted_keys,
                expected_job_id=JOB_ID,
                expected_project_digest=PROJECT_DIGEST,
                expected_criteria_digest=CRITERIA_DIGEST,
                expected_harness_version="harness-1",
                expected_harness_digest="d" * 64,
                expected_resource_profile_version="discord-small-v1",
                expected_criterion_ids=["AC-01"],
                now=NOW,
                max_memory_bytes=9 * 1024 * 1024 * 1024,
            )

    def test_zero_policy_limit_is_rejected(self):
        raw = self.signed(self.valid_report())
        with self.assertRaises(SandboxReportError):
            verify_sandbox_report(
                raw,
                trusted_keys=self.trusted_keys,
                expected_job_id=JOB_ID,
                expected_project_digest=PROJECT_DIGEST,
                expected_criteria_digest=CRITERIA_DIGEST,
                expected_harness_version="harness-1",
                expected_harness_digest="d" * 64,
                expected_resource_profile_version="discord-small-v1",
                expected_criterion_ids=["AC-01"],
                now=NOW,
                max_output_bytes=0,
            )

    def test_valid_signed_pass_is_accepted(self):
        result = self.verify(self.signed(self.valid_report()))
        self.assertEqual(result["status"], "PASS")
        self.assertTrue(result["verified_signature"])
        self.assertTrue(result["vm_destroyed"])

    def test_tampering_after_signing_is_rejected(self):
        report = self.valid_report()
        raw = self.signed(report)
        changed = json.loads(raw)
        changed["status"] = "FAIL"
        with self.assertRaises(SandboxReportError):
            self.verify(json.dumps(changed))

    def test_unknown_signing_key_is_rejected(self):
        report = self.valid_report()
        report["key_id"] = "untrusted-key"
        with self.assertRaises(SandboxReportError):
            self.verify(self.signed(report))

    def test_project_digest_mismatch_is_rejected(self):
        report = self.valid_report()
        report["project_digest"] = "c" * 64
        with self.assertRaises(SandboxReportError):
            self.verify(self.signed(report))

    def test_missing_criterion_is_rejected(self):
        report = self.valid_report()
        report["criteria"] = []
        with self.assertRaises(SandboxReportError):
            self.verify(self.signed(report))

    def test_criterion_order_or_identity_mismatch_is_rejected(self):
        report = self.valid_report()
        report["criteria"][0]["criterion_id"] = "AC-02"
        with self.assertRaises(SandboxReportError):
            self.verify(self.signed(report))

    def test_pass_with_failed_assertion_is_rejected(self):
        report = self.valid_report()
        report["criteria"][0]["assertions"][0]["status"] = "FAIL"
        with self.assertRaises(SandboxReportError):
            self.verify(self.signed(report))

    def test_pass_without_vm_cleanup_is_rejected(self):
        report = self.valid_report()
        report["resource_usage"]["vm_destroyed"] = False
        with self.assertRaises(SandboxReportError):
            self.verify(self.signed(report))

    def test_resource_limit_exceeded_is_rejected(self):
        report = self.valid_report()
        report["resource_usage"]["peak_memory_bytes"] = 1024 * 1024 * 1024
        with self.assertRaises(SandboxReportError):
            self.verify(self.signed(report))

    def test_expired_report_is_rejected(self):
        report = self.valid_report()
        report["expires_at"] = "2026-12-20T11:59:59Z"
        with self.assertRaises(SandboxReportError):
            self.verify(self.signed(report))

    def test_report_is_expired_at_exact_expiry_instant(self):
        report = self.valid_report()
        report["expires_at"] = "2026-12-20T12:00:00Z"
        with self.assertRaises(SandboxReportError):
            self.verify(self.signed(report))

    def test_duplicate_json_keys_are_rejected(self):
        with self.assertRaises(SandboxReportError):
            self.verify('{"report_id":"first","report_id":"second"}')

    def test_boolean_schema_version_is_rejected(self):
        report = self.valid_report()
        report["schema_version"] = True
        with self.assertRaises(SandboxReportError):
            self.verify(self.signed(report))

    def test_non_object_report_is_rejected(self):
        with self.assertRaises(SandboxReportError):
            self.verify("[]")

    def test_extra_top_level_field_is_rejected(self):
        report = self.valid_report()
        report["guest_claimed_pass"] = True
        with self.assertRaises(SandboxReportError):
            self.verify(self.signed(report))


    def test_unhashable_overall_status_is_rejected(self):
        report = self.valid_report()
        report["status"] = []
        with self.assertRaises(SandboxReportError):
            self.verify(self.signed(report))

    def test_unhashable_criterion_status_is_rejected(self):
        report = self.valid_report()
        report["criteria"][0]["status"] = []
        with self.assertRaises(SandboxReportError):
            self.verify(self.signed(report))

    def test_unhashable_assertion_status_is_rejected(self):
        report = self.valid_report()
        report["criteria"][0]["assertions"][0]["status"] = {}
        with self.assertRaises(SandboxReportError):
            self.verify(self.signed(report))

    def test_non_utc_timestamp_offset_is_rejected(self):
        report = self.valid_report()
        report["started_at"] = "2026-12-20T11:59:30+00:00"
        with self.assertRaises(SandboxReportError):
            self.verify(self.signed(report))

    def test_signed_fail_report_is_reported_as_fail(self):
        report = self.valid_report()
        report["status"] = "FAIL"
        report["criteria"][0]["status"] = "FAIL"
        report["criteria"][0]["assertions"][0]["status"] = "FAIL"
        result = self.verify(self.signed(report))
        self.assertEqual(result["status"], "FAIL")



    def test_harness_digest_mismatch_is_rejected(self):
        report = self.valid_report()
        report["harness_digest"] = "e" * 64
        with self.assertRaises(SandboxReportError):
            self.verify(self.signed(report))

    def test_process_limit_exceeded_is_rejected(self):
        report = self.valid_report()
        report["resource_usage"]["process_count"] = 65
        with self.assertRaises(SandboxReportError):
            self.verify(self.signed(report))

    def test_wall_clock_deadline_exceeded_is_rejected(self):
        report = self.valid_report()
        report["finished_at"] = "2026-12-20T12:01:00Z"
        report["issued_at"] = "2026-12-20T12:01:05Z"
        report["expires_at"] = "2026-12-20T12:05:00Z"
        with self.assertRaises(SandboxReportError):
            self.verify(self.signed(report))

    def test_resource_profile_version_mismatch_is_rejected(self):
        report = self.valid_report()
        report["resource_profile_version"] = "unknown-profile"
        with self.assertRaises(SandboxReportError):
            self.verify(self.signed(report))


if __name__ == "__main__":
    unittest.main()
