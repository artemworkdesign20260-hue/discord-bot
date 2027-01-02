import copy
import unittest

from provider_resource_evidence import (
    ProviderDestroyReceipt,
    ProviderResourceIdentity,
    receipt_claims_absence,
)


class ProviderResourceEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.identity = ProviderResourceIdentity.from_mapping({
            "provider": "render",
            "account_scope": "qa-workspace-123",
            "resource_type": "service",
            "resource_id": "srv-abc123",
            "create_operation_id": "create-op-123",
            "job_id": "qa-job-123",
            "tenant_id": "tenant-123",
            "attempt_number": 2,
            "artifact_sha256": "a" * 64,
        })
        self.receipt = {
            **self.identity.to_mapping(),
            "destroy_operation_id": "destroy-op-123",
            "observed_state": "ABSENT",
            "observed_at": "2026-12-31T12:00:00+00:00",
            "adapter_verification_id": "verify-123",
        }

    def test_exact_identity_round_trip_only_reports_claimed_absence(self):
        parsed = ProviderDestroyReceipt.from_mapping(self.receipt, expected=self.identity)
        self.assertEqual(parsed.to_mapping(), self.receipt)
        self.assertTrue(receipt_claims_absence(parsed))

    def test_worker_provider_cleanup_claim_is_not_authoritative_absence_evidence(self):
        # The signed Worker/Provider receipt format records cleanup_status
        # and a resource_id, but it does not carry the durable provider/account
        # identity or an independently observed read-after-delete state.
        # It must never be accepted as a ProviderDestroyReceipt.
        worker_provider_claim = {
            "version": 1,
            "issuer": "cloud-provider",
            "key_id": "provider-key-01",
            "job_id": self.identity.job_id,
            "tenant_id": self.identity.tenant_id,
            "attempt_count": self.identity.attempt_number,
            "lease_revision": 9,
            "artifact_sha256": self.identity.artifact_sha256,
            "qa_profile": "discord-offline-v1",
            "runner_image_digest": "b" * 64,
            "receipt_id": "providerCleanupNonce_123456",
            "issued_at": 1_798_732_800,
            "expires_at": 1_798_732_920,
            "worker_id": "worker-attempt-0002",
            "resource_id": self.identity.resource_id,
            "isolation_status": "ISOLATED",
            "isolation_attestation_sha256": "c" * 64,
            "cleanup_status": "DELETED",
        }
        with self.assertRaisesRegex(ValueError, "missing or unsupported fields"):
            ProviderDestroyReceipt.from_mapping(
                worker_provider_claim, expected=self.identity
            )

    def test_rejects_cross_tenant_or_cross_job_receipt(self):
        for field, value in (("tenant_id", "other-tenant"), ("job_id", "other-job")):
            with self.subTest(field=field):
                item = dict(self.receipt, **{field: value})
                with self.assertRaisesRegex(ValueError, "does not match"):
                    ProviderDestroyReceipt.from_mapping(item, expected=self.identity)

    def test_rejects_wrong_attempt_or_artifact(self):
        for field, value in (("attempt_number", 1), ("artifact_sha256", "b" * 64)):
            with self.subTest(field=field):
                item = dict(self.receipt, **{field: value})
                with self.assertRaisesRegex(ValueError, "does not match"):
                    ProviderDestroyReceipt.from_mapping(item, expected=self.identity)

    def test_rejects_wrong_provider_account_or_resource(self):
        for field, value in (
            ("provider", "other-provider"),
            ("account_scope", "other-account"),
            ("resource_type", "database"),
            ("resource_id", "other-resource"),
            ("create_operation_id", "other-create-op"),
        ):
            with self.subTest(field=field):
                item = dict(self.receipt, **{field: value})
                with self.assertRaisesRegex(ValueError, "does not match"):
                    ProviderDestroyReceipt.from_mapping(item, expected=self.identity)

    def test_unknown_or_secret_fields_are_rejected(self):
        item = dict(self.receipt, api_token="must-not-appear")
        with self.assertRaisesRegex(ValueError, "unsupported fields"):
            ProviderDestroyReceipt.from_mapping(item, expected=self.identity)

    def test_unknown_and_non_absent_states_do_not_confirm_absence(self):
        for state in ("PRESENT", "DELETING", "UNKNOWN"):
            item = dict(self.receipt, observed_state=state)
            parsed = ProviderDestroyReceipt.from_mapping(item, expected=self.identity)
            self.assertFalse(receipt_claims_absence(parsed))
        item = dict(self.receipt, observed_state="GONE")
        with self.assertRaisesRegex(ValueError, "observed state"):
            ProviderDestroyReceipt.from_mapping(item, expected=self.identity)
        item = dict(self.receipt, observed_state=[])
        with self.assertRaisesRegex(ValueError, "observed state"):
            ProviderDestroyReceipt.from_mapping(item, expected=self.identity)
        with self.assertRaisesRegex(ValueError, "expected provider resource identity"):
            ProviderDestroyReceipt.from_mapping(self.receipt, expected=None)

    def test_expected_identity_is_revalidated_even_if_directly_constructed(self):
        invalid_expected = ProviderResourceIdentity(
            provider="render",
            account_scope="qa-workspace-123",
            resource_type="service",
            resource_id="srv-abc123",
            create_operation_id="create-op-123",
            job_id="qa-job-123",
            tenant_id="tenant-123",
            attempt_number=True,
            artifact_sha256="a" * 64,
        )
        with self.assertRaisesRegex(ValueError, "expected provider resource identity is invalid"):
            ProviderDestroyReceipt.from_mapping(self.receipt, expected=invalid_expected)

    def test_directly_constructed_invalid_receipt_cannot_confirm_absence(self):
        invalid = ProviderDestroyReceipt(
            provider="render",
            account_scope="qa-workspace-123",
            resource_type="service",
            resource_id="srv-abc123",
            create_operation_id="create-op-123",
            destroy_operation_id="destroy-op-123",
            job_id="qa-job-123",
            tenant_id="tenant-123",
            attempt_number=True,
            artifact_sha256="a" * 64,
            observed_state="ABSENT",
            observed_at="2026-12-31T12:00:00+00:00",
            adapter_verification_id="verify-123",
        )
        self.assertFalse(receipt_claims_absence(invalid))

        malformed = ProviderDestroyReceipt(
            provider="render",
            account_scope="qa-workspace-123",
            resource_type="service",
            resource_id="srv-abc123",
            create_operation_id="create-op-123",
            destroy_operation_id="destroy-op-123",
            job_id="qa-job-123",
            tenant_id="tenant-123",
            attempt_number=2,
            artifact_sha256="not-a-digest",
            observed_state="ABSENT",
            observed_at="2026-12-31T12:00:00+00:00",
            adapter_verification_id="verify-123",
        )
        self.assertFalse(receipt_claims_absence(malformed))
        self.assertFalse(receipt_claims_absence({"observed_state": "ABSENT"}))

    def test_destroy_operation_must_not_reuse_create_operation_id(self):
        item = dict(
            self.receipt,
            destroy_operation_id=self.identity.create_operation_id,
        )
        with self.assertRaisesRegex(ValueError, "must differ from the create operation"):
            ProviderDestroyReceipt.from_mapping(item, expected=self.identity)

    def test_timestamp_must_be_timezone_aware(self):
        item = dict(self.receipt, observed_at="2026-12-31T12:00:00")
        with self.assertRaisesRegex(ValueError, "observation time"):
            ProviderDestroyReceipt.from_mapping(item, expected=self.identity)

    def test_timestamp_must_use_bounded_rfc3339_shape(self):
        for observed_at in (
            "2026-12-31 12:00:00+00:00",
            "2026-12-31x12:00:00+00:00",
            "2026-12-31T12:00:00." + ("1" * 100) + "+00:00",
        ):
            with self.subTest(observed_at=observed_at):
                item = dict(self.receipt, observed_at=observed_at)
                with self.assertRaisesRegex(ValueError, "observation time"):
                    ProviderDestroyReceipt.from_mapping(item, expected=self.identity)

    def test_timestamp_accepts_bounded_fraction_and_utc_z(self):
        for observed_at in (
            "2026-12-31T12:00:00.123456+00:00",
            "2026-12-31T12:00:00Z",
        ):
            with self.subTest(observed_at=observed_at):
                item = dict(self.receipt, observed_at=observed_at)
                parsed = ProviderDestroyReceipt.from_mapping(item, expected=self.identity)
                self.assertEqual(parsed.observed_at, observed_at)

    def test_identity_rejects_boolean_attempt_and_non_digest(self):
        value = self.identity.to_mapping()
        value["attempt_number"] = True
        with self.assertRaisesRegex(ValueError, "attempt number"):
            ProviderResourceIdentity.from_mapping(value)
        value = self.identity.to_mapping()
        value["artifact_sha256"] = "not-a-digest"
        with self.assertRaisesRegex(ValueError, "artifact digest"):
            ProviderResourceIdentity.from_mapping(value)
        value = self.identity.to_mapping()
        value["resource_type"] = "Bad Type"
        with self.assertRaisesRegex(ValueError, "resource type"):
            ProviderResourceIdentity.from_mapping(value)


if __name__ == "__main__":
    unittest.main()
