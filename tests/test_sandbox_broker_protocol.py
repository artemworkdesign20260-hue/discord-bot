import json
import unittest
from datetime import datetime, timezone

from sandbox_broker_protocol import (
    SandboxJobError,
    _canonical_json,
    create_job_record,
    transition_job,
    validate_job_request,
)


NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def request():
    return {
        "schema_version": 1,
        "job_id": "job-123",
        "tenant_id": "tenant-1",
        "idempotency_key": "idem-123",
        "request_nonce": "nonce-123",
        "issued_at": "2026-12-20T11:59:30Z",
        "expires_at": "2026-12-20T12:01:30Z",
        "project_digest": "a" * 64,
        "criteria_digest": "b" * 64,
        "harness_version": "harness-1",
        "harness_digest": "c" * 64,
        "dsl_version": "1",
        "resource_profile_version": "discord-small-v1",
        "bundle_size_bytes": 1024,
    }


class SandboxBrokerProtocolTests(unittest.TestCase):
    def validate(self, value=None):
        return validate_job_request(
            json.dumps(request() if value is None else value),
            now=NOW,
        )

    def test_canonical_json_rejects_excessive_nesting_safely(self):
        nested = []
        for _ in range(1500):
            nested = [nested]
        with self.assertRaises(SandboxJobError):
            _canonical_json({"nested": nested})

    def test_canonical_json_rejects_excessive_value_count(self):
        with self.assertRaises(SandboxJobError):
            _canonical_json({"items": list(range(5000))})

    def test_canonical_json_rejects_non_string_object_keys(self):
        with self.assertRaises(SandboxJobError):
            _canonical_json({"nested": {1: "not a JSON object key"}})

    def test_valid_request_is_normalized_and_fingerprinted(self):
        result = self.validate()
        self.assertEqual(result["job_id"], "job-123")
        self.assertEqual(len(result["request_fingerprint"]), 64)

    def test_fingerprint_is_deterministic_for_key_order(self):
        first = self.validate()
        reversed_request = dict(reversed(list(request().items())))
        second = self.validate(reversed_request)
        self.assertEqual(first["request_fingerprint"], second["request_fingerprint"])

    def test_unknown_or_missing_fields_are_rejected(self):
        value = request()
        value["unexpected"] = True
        with self.assertRaises(SandboxJobError):
            self.validate(value)
        value = request()
        del value["tenant_id"]
        with self.assertRaises(SandboxJobError):
            self.validate(value)

    def test_boolean_schema_version_is_rejected(self):
        value = request()
        value["schema_version"] = True
        with self.assertRaises(SandboxJobError):
            self.validate(value)

    def test_invalid_digest_is_rejected(self):
        value = request()
        value["project_digest"] = "A" * 64
        with self.assertRaises(SandboxJobError):
            self.validate(value)

    def test_duplicate_json_keys_are_rejected(self):
        raw = json.dumps(request())
        raw = raw[:-1] + ',"job_id":"other"}'
        with self.assertRaises(SandboxJobError):
            validate_job_request(raw, now=NOW)

    def test_unhashable_profile_and_dsl_values_are_rejected(self):
        for field in ("resource_profile_version", "dsl_version"):
            value = request()
            value[field] = []
            with self.subTest(field=field), self.assertRaises(SandboxJobError):
                self.validate(value)

    def test_tampered_validated_request_fingerprint_is_rejected(self):
        value = self.validate()
        value["tenant_id"] = "different-tenant"
        with self.assertRaises(SandboxJobError):
            create_job_record(value)

    def test_unknown_resource_profile_is_rejected(self):
        value = request()
        value["resource_profile_version"] = "unrestricted"
        with self.assertRaises(SandboxJobError):
            self.validate(value)

    def test_unknown_dsl_version_is_rejected(self):
        value = request()
        value["dsl_version"] = "2"
        with self.assertRaises(SandboxJobError):
            self.validate(value)

    def test_bundle_size_boolean_zero_and_over_limit_are_rejected(self):
        for size in (True, 0, 20 * 1024 * 1024 + 1):
            value = request()
            value["bundle_size_bytes"] = size
            with self.subTest(size=size), self.assertRaises(SandboxJobError):
                self.validate(value)

    def test_expired_request_is_rejected(self):
        value = request()
        value["expires_at"] = "2026-12-20T11:59:59Z"
        with self.assertRaises(SandboxJobError):
            self.validate(value)

    def test_excessive_validity_window_is_rejected(self):
        value = request()
        value["expires_at"] = "2026-12-20T12:03:00Z"
        with self.assertRaises(SandboxJobError):
            self.validate(value)

    def test_non_utc_timestamp_is_rejected(self):
        value = request()
        value["issued_at"] = "2026-12-20T11:59:30+01:00"
        with self.assertRaises(SandboxJobError):
            self.validate(value)

    def test_oversized_and_non_json_requests_are_rejected(self):
        with self.assertRaises(SandboxJobError):
            validate_job_request(" " * 16385, now=NOW)
        with self.assertRaises(SandboxJobError):
            validate_job_request("{", now=NOW)

    def test_initial_state_is_queued(self):
        record = create_job_record(self.validate())
        self.assertEqual(record["state"], "QUEUED")
        self.assertEqual(record["revision"], 0)

    def test_execution_lifecycle_hands_off_to_cleanup_without_terminalizing(self):
        record = create_job_record(self.validate())
        for state in ("VALIDATING", "STARTING", "RUNNING", "COLLECTING"):
            record = transition_job(record, state, expected_revision=record["revision"])
        pending = transition_job(
            record, "CLEANUP_PENDING", expected_revision=record["revision"],
        )
        self.assertEqual(pending["state"], "CLEANUP_PENDING")
        self.assertEqual(pending["revision"], 5)
        for terminal in ("PASS", "FAIL", "CANNOT_VERIFY", "INFRA_ERROR", "TIMEOUT", "CANCELLED"):
            with self.subTest(terminal=terminal), self.assertRaises(SandboxJobError):
                transition_job(
                    pending, terminal, expected_revision=pending["revision"],
                    verified_report=(terminal == "PASS"), vm_cleanup_confirmed=True,
                )
        self.assertEqual(pending["state"], "CLEANUP_PENDING")

    def test_transition_rejects_tampered_persisted_record(self):
        record = create_job_record(self.validate())
        record["tenant_id"] = "attacker-tenant"
        with self.assertRaises(SandboxJobError):
            transition_job(record, "VALIDATING", expected_revision=0)

    def test_transition_rejects_malformed_state_types_without_type_error(self):
        record = create_job_record(self.validate())
        malformed = dict(record)
        malformed["state"] = []
        with self.assertRaises(SandboxJobError):
            transition_job(malformed, "VALIDATING", expected_revision=0)
        with self.assertRaises(SandboxJobError):
            transition_job(record, [], expected_revision=0)

    def test_transition_rejects_missing_or_extra_persisted_fields(self):
        record = create_job_record(self.validate())
        missing = dict(record)
        del missing["tenant_id"]
        with self.assertRaises(SandboxJobError):
            transition_job(missing, "VALIDATING", expected_revision=0)
        extra = dict(record)
        extra["untrusted"] = "value"
        with self.assertRaises(SandboxJobError):
            transition_job(extra, "VALIDATING", expected_revision=0)

    def test_transition_rejects_negative_or_boolean_persisted_revision(self):
        record = create_job_record(self.validate())
        for revision in (-1, True):
            malformed = dict(record)
            malformed["revision"] = revision
            with self.subTest(revision=revision), self.assertRaises(SandboxJobError):
                transition_job(malformed, "VALIDATING", expected_revision=0)

    def test_stale_revision_is_rejected(self):
        record = create_job_record(self.validate())
        with self.assertRaises(SandboxJobError):
            transition_job(record, "VALIDATING", expected_revision=1)

    def test_invalid_transition_is_rejected(self):
        record = create_job_record(self.validate())
        with self.assertRaises(SandboxJobError):
            transition_job(record, "RUNNING", expected_revision=0)

    def test_terminal_state_cannot_be_reopened(self):
        record = create_job_record(self.validate())
        record = transition_job(record, "CANCELLED", expected_revision=0)
        with self.assertRaises(SandboxJobError):
            transition_job(record, "QUEUED", expected_revision=1)

    def test_cleanup_pending_is_nonterminal_and_cannot_self_finalize(self):
        record = create_job_record(self.validate())
        for state in ("VALIDATING", "STARTING", "RUNNING", "COLLECTING"):
            record = transition_job(record, state, expected_revision=record["revision"])
        pending = transition_job(
            record, "CLEANUP_PENDING", expected_revision=record["revision"],
        )
        self.assertEqual(pending["state"], "CLEANUP_PENDING")
        self.assertEqual(pending["revision"], record["revision"] + 1)
        self.assertNotIn(pending["state"], {
            "PASS", "FAIL", "CANNOT_VERIFY", "INFRA_ERROR", "TIMEOUT", "CANCELLED",
        })
        with self.assertRaises(SandboxJobError):
            transition_job(
                pending, "FAIL", expected_revision=pending["revision"],
                vm_cleanup_confirmed=True,
            )

    def test_cleanup_pending_can_be_entered_from_active_execution_stages(self):
        stage_paths = {
            "VALIDATING": ("VALIDATING",),
            "STARTING": ("VALIDATING", "STARTING"),
            "RUNNING": ("VALIDATING", "STARTING", "RUNNING"),
        }
        for state, path in stage_paths.items():
            record = create_job_record(self.validate())
            for stage in path:
                record = transition_job(record, stage, expected_revision=record["revision"])
            pending = transition_job(
                record, "CLEANUP_PENDING", expected_revision=record["revision"],
            )
            self.assertEqual(pending["state"], "CLEANUP_PENDING")

    def test_non_pass_transition_cannot_claim_pass_evidence(self):
        record = create_job_record(self.validate())
        with self.assertRaises(SandboxJobError):
            transition_job(
                record, "VALIDATING", expected_revision=0,
                verified_report=True,
            )

    def test_execution_workers_cannot_terminalize_any_outcome(self):
        for terminal_state in ("PASS", "FAIL", "CANNOT_VERIFY", "INFRA_ERROR", "TIMEOUT", "CANCELLED"):
            record = create_job_record(self.validate())
            for state in ("VALIDATING", "STARTING", "RUNNING", "COLLECTING"):
                record = transition_job(record, state, expected_revision=record["revision"])
            with self.subTest(terminal_state=terminal_state), self.assertRaises(SandboxJobError):
                transition_job(
                    record, terminal_state,
                    expected_revision=record["revision"],
                    verified_report=(terminal_state == "PASS"),
                    vm_cleanup_confirmed=True,
                )

    def test_cancellation_after_execution_must_wait_for_cleanup_supervisor(self):
        record = create_job_record(self.validate())
        record = transition_job(record, "VALIDATING", expected_revision=0)
        with self.assertRaises(SandboxJobError):
            transition_job(record, "CANCELLED", expected_revision=1)
        with self.assertRaises(SandboxJobError):
            transition_job(
                record, "CANCELLED", expected_revision=1,
                vm_cleanup_confirmed=True,
            )
        pending = transition_job(
            record, "CLEANUP_PENDING", expected_revision=1,
        )
        self.assertEqual(pending["state"], "CLEANUP_PENDING")

    def test_invalid_evidence_types_are_rejected(self):
        record = create_job_record(self.validate())
        with self.assertRaises(SandboxJobError):
            transition_job(
                record, "VALIDATING", expected_revision=0,
                verified_report=1,
            )


if __name__ == "__main__":
    unittest.main()
