import base64
import unittest
from dataclasses import replace
from datetime import datetime, timezone

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from sandbox_worker_receipts import (
    ReceiptTrustUnavailable,
    ReceiptVerificationError,
    WorkerAssignment,
    canonical_receipt_bytes,
    parse_receipt_envelope,
    verify_worker_and_cleanup_receipts,
)


class FakeKeyRegistry:
    def __init__(self, keys):
        self.keys = keys

    async def lookup_public_key(self, issuer, key_id, purpose):
        return self.keys.get((issuer, key_id, purpose))


class FakeReplayStore:
    def __init__(self):
        self.consumed = set()
        self.calls = []

    async def consume_many(self, entries, *, expires_at, now):
        self.calls.append((entries, expires_at, now))
        if any(entry in self.consumed for entry in entries):
            return False
        self.consumed.update(entries)
        return True



class FakeAtomicEvidenceStore:
    requires_atomic_evidence_persistence = True

    def __init__(self, *, result=True, missing_method=False):
        self.result = result
        self.calls = []
        self.missing_method = missing_method

    async def persist_verified_pair(self, receipt, *, expires_at, now):
        if self.missing_method:
            raise AssertionError("This method must not be called.")
        self.calls.append((receipt, expires_at, now))
        return self.result

    async def consume_many(self, *args, **kwargs):
        raise AssertionError("Atomic production adapter must never use nonce-only fallback.")


class SandboxWorkerReceiptTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 2_000_000_000
        self.assignment = WorkerAssignment(
            job_id="qa-job-123",
            tenant_id="tenant-alpha-01",
            attempt_count=2,
            worker_id="worker-attempt-0002",
            lease_revision=9,
            artifact_sha256="a" * 64,
            qa_profile="discord-offline-v1",
            runner_image_digest="b" * 64,
        )
        self.worker_private = Ed25519PrivateKey.generate()
        self.provider_private = Ed25519PrivateKey.generate()
        self.registry = FakeKeyRegistry({
            (self.assignment.worker_id, "worker-key-01", "worker-result"):
                self.public_bytes(self.worker_private),
            ("cloud-provider", "provider-key-01", "provider-cleanup"):
                self.public_bytes(self.provider_private),
        })
        self.replay = FakeReplayStore()
        self.worker = {
            "version": 1,
            "issuer": self.assignment.worker_id,
            "key_id": "worker-key-01",
            "job_id": self.assignment.job_id,
            "tenant_id": self.assignment.tenant_id,
            "attempt_count": self.assignment.attempt_count,
            "lease_revision": self.assignment.lease_revision,
            "artifact_sha256": self.assignment.artifact_sha256,
            "qa_profile": self.assignment.qa_profile,
            "runner_image_digest": self.assignment.runner_image_digest,
            "receipt_id": "workerReceiptNonce_123456",
            "issued_at": self.now - 20,
            "expires_at": self.now + 120,
            "status": "PASSED",
            "checks_passed": True,
            "health_check_passed": True,
            "test_report_sha256": "c" * 64,
        }
        self.provider = {
            "version": 1,
            "issuer": "cloud-provider",
            "key_id": "provider-key-01",
            "job_id": self.assignment.job_id,
            "tenant_id": self.assignment.tenant_id,
            "attempt_count": self.assignment.attempt_count,
            "lease_revision": self.assignment.lease_revision,
            "artifact_sha256": self.assignment.artifact_sha256,
            "qa_profile": self.assignment.qa_profile,
            "runner_image_digest": self.assignment.runner_image_digest,
            "worker_id": self.assignment.worker_id,
            "receipt_id": "providerCleanupNonce_123456",
            "issued_at": self.now - 5,
            "expires_at": self.now + 120,
            "resource_id": "container-resource-123",
            "isolation_status": "ISOLATED",
            "isolation_attestation_sha256": "d" * 64,
            "cleanup_status": "DELETED",
        }

    @staticmethod
    def public_bytes(private_key):
        return private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )

    @staticmethod
    def envelope(payload, private_key):
        signature = private_key.sign(canonical_receipt_bytes(payload))
        encoded = base64.urlsafe_b64encode(signature).decode("ascii").rstrip("=")
        return {"payload": dict(payload), "signature": encoded}

    def envelopes(self, worker=None, provider=None):
        return (
            self.envelope(worker or self.worker, self.worker_private),
            self.envelope(provider or self.provider, self.provider_private),
        )

    async def verify(self, worker=None, provider=None):
        worker_envelope, provider_envelope = self.envelopes(worker, provider)
        return await verify_worker_and_cleanup_receipts(
            self.assignment,
            worker_envelope,
            provider_envelope,
            key_registry=self.registry,
            replay_store=self.replay,
            expected_provider_issuer="cloud-provider",
            now=self.now,
        )

    async def test_valid_dual_signed_receipts_bind_to_exact_assignment(self):
        result = await self.verify()
        self.assertEqual(result.assignment, self.assignment)
        self.assertEqual(result.status, "PASSED")
        self.assertEqual(result.provider_resource_id, "container-resource-123")
        self.assertEqual(result.provider_receipt_issued_at, self.now - 5)
        self.assertFalse(hasattr(result, "cleanup_observed_at"))
        worker_envelope, provider_envelope = self.envelopes()
        self.assertEqual(
            result.worker_payload_canonical_json,
            canonical_receipt_bytes(self.worker),
        )
        self.assertEqual(
            result.worker_signature_bytes,
            base64.urlsafe_b64decode(worker_envelope["signature"] + "=="),
        )
        self.assertEqual(
            result.provider_payload_canonical_json,
            canonical_receipt_bytes(self.provider),
        )
        self.assertEqual(
            result.provider_signature_bytes,
            base64.urlsafe_b64decode(provider_envelope["signature"] + "=="),
        )
        self.assertEqual(len(self.replay.calls), 1)
        self.assertEqual(len(self.replay.calls[0][0]), 2)


    async def test_atomic_evidence_store_persists_verified_pair_instead_of_nonce_only_fallback(self):
        store = FakeAtomicEvidenceStore()
        worker_envelope, provider_envelope = self.envelopes()
        result = await verify_worker_and_cleanup_receipts(
            self.assignment,
            worker_envelope,
            provider_envelope,
            key_registry=self.registry,
            replay_store=store,
            expected_provider_issuer="cloud-provider",
            now=self.now,
        )
        self.assertEqual(len(store.calls), 1)
        persisted, expires_at, now = store.calls[0]
        self.assertIs(persisted, result)
        self.assertEqual(expires_at, self.now + 120)
        self.assertEqual(now, self.now)
        self.assertEqual(persisted.worker_payload_canonical_json, canonical_receipt_bytes(self.worker))

    async def test_atomic_evidence_requirement_rejects_nonce_only_adapter(self):
        class NonceOnlyProductionStore(FakeReplayStore):
            requires_atomic_evidence_persistence = True

        store = NonceOnlyProductionStore()
        worker_envelope, provider_envelope = self.envelopes()
        with self.assertRaisesRegex(ReceiptTrustUnavailable, "atomic evidence persistence"):
            await verify_worker_and_cleanup_receipts(
                self.assignment,
                worker_envelope,
                provider_envelope,
                key_registry=self.registry,
                replay_store=store,
                expected_provider_issuer="cloud-provider",
                now=self.now,
            )
        self.assertEqual(store.calls, [])


    async def test_receipt_issuance_must_fall_within_authoritative_assignment_window(self):
        assignment = replace(
            self.assignment,
            assigned_at=datetime.fromtimestamp(self.now - 10, tz=timezone.utc),
            lease_deadline_at=datetime.fromtimestamp(self.now + 60, tz=timezone.utc),
        )
        worker = dict(self.worker, issued_at=self.now - 100)
        provider = dict(self.provider, issued_at=self.now - 90)
        worker_envelope, provider_envelope = self.envelopes(worker, provider)
        with self.assertRaisesRegex(ReceiptVerificationError, "authoritative assignment window"):
            await verify_worker_and_cleanup_receipts(
                assignment,
                worker_envelope,
                provider_envelope,
                key_registry=self.registry,
                replay_store=self.replay,
                expected_provider_issuer="cloud-provider",
                now=self.now,
            )
        self.assertEqual(self.replay.calls, [])

        expired_assignment = replace(
            self.assignment,
            assigned_at=datetime.fromtimestamp(self.now - 300, tz=timezone.utc),
            lease_deadline_at=datetime.fromtimestamp(self.now - 90, tz=timezone.utc),
        )
        worker_envelope, provider_envelope = self.envelopes()
        with self.assertRaisesRegex(ReceiptVerificationError, "authoritative assignment window"):
            await verify_worker_and_cleanup_receipts(
                expired_assignment,
                worker_envelope,
                provider_envelope,
                key_registry=self.registry,
                replay_store=self.replay,
                expected_provider_issuer="cloud-provider",
                now=self.now,
            )
        self.assertEqual(self.replay.calls, [])

    async def test_replay_retention_covers_the_longer_receipt_expiry(self):
        worker = dict(self.worker, expires_at=self.now + 200)
        provider = dict(self.provider, expires_at=self.now + 60)
        await self.verify(worker, provider)
        self.assertEqual(self.replay.calls[0][1], self.now + 200)

    async def test_replay_is_rejected(self):
        await self.verify()
        with self.assertRaisesRegex(ReceiptVerificationError, "already been used"):
            await self.verify()
        self.assertEqual(len(self.replay.calls), 2)

    async def test_tenant_attempt_revision_and_artifact_substitution_are_rejected(self):
        for field, value in (
            ("tenant_id", "tenant-other-99"),
            ("attempt_count", 3),
            ("lease_revision", 10),
            ("artifact_sha256", "e" * 64),
            ("runner_image_digest", "f" * 64),
        ):
            with self.subTest(field=field):
                worker = dict(self.worker, **{field: value})
                with self.assertRaises(ReceiptVerificationError):
                    await self.verify(worker=worker)
        self.assertEqual(self.replay.calls, [])

    async def test_provider_must_attest_same_worker_and_resource_cleanup(self):
        for changes in (
            {"worker_id": "worker-other-0003"},
            {"cleanup_status": "CLEANUP_PENDING"},
            {"isolation_status": "UNKNOWN"},
            {"isolation_attestation_sha256": "invalid"},
        ):
            with self.subTest(changes=changes):
                provider = dict(self.provider, **changes)
                with self.assertRaises(ReceiptVerificationError):
                    await self.verify(provider=provider)
        self.assertEqual(self.replay.calls, [])

    async def test_provider_issuer_must_match_configured_provider(self):
        provider = dict(self.provider, issuer="other-cloud-provider")
        with self.assertRaisesRegex(ReceiptVerificationError, "configured provider"):
            await self.verify(provider=provider)
        self.assertEqual(self.replay.calls, [])

    async def test_receipt_payload_is_snapshotted_before_async_key_lookup(self):
        worker_envelope, provider_envelope = self.envelopes()

        class MutatingRegistry(FakeKeyRegistry):
            async def lookup_public_key(inner_self, issuer, key_id, purpose):
                if purpose == "worker-result":
                    # Both caller-owned envelopes must already be snapshotted
                    # before the first asynchronous trust lookup.
                    provider_envelope["payload"]["receipt_id"] = "attackerChosenNonce_123456"
                    provider_envelope["payload"]["cleanup_status"] = "CLEANUP_PENDING"
                elif purpose == "provider-cleanup":
                    # Mutation after the Worker signature check must not change
                    # the Worker result or the replay identity to be consumed.
                    worker_envelope["payload"]["receipt_id"] = "attackerChosenNonce_123456"
                    worker_envelope["payload"]["status"] = "FAILED"
                return await super(MutatingRegistry, inner_self).lookup_public_key(
                    issuer, key_id, purpose
                )

        result = await verify_worker_and_cleanup_receipts(
            self.assignment,
            worker_envelope,
            provider_envelope,
            key_registry=MutatingRegistry(self.registry.keys),
            replay_store=self.replay,
            expected_provider_issuer="cloud-provider",
            now=self.now,
        )
        self.assertEqual(result.status, "PASSED")
        self.assertEqual(
            self.replay.calls[0][0][0][3], "workerReceiptNonce_123456"
        )
        self.assertEqual(
            worker_envelope["payload"]["receipt_id"],
            "attackerChosenNonce_123456",
        )
        self.assertEqual(
            self.replay.calls[0][0][1][3],
            "providerCleanupNonce_123456",
        )
        self.assertEqual(
            result.provider_payload_canonical_json,
            canonical_receipt_bytes(self.provider),
        )
        self.assertEqual(
            provider_envelope["payload"]["receipt_id"],
            "attackerChosenNonce_123456",
        )

    async def test_provider_cleanup_must_follow_worker_execution(self):
        provider = dict(self.provider, issued_at=self.now - 30)
        with self.assertRaisesRegex(ReceiptVerificationError, "execution window"):
            await self.verify(provider=provider)
        self.assertEqual(self.replay.calls, [])

    async def test_passed_requires_successful_checks_and_health(self):
        worker = dict(self.worker, checks_passed=False)
        with self.assertRaisesRegex(ReceiptVerificationError, "PASSED requires"):
            await self.verify(worker=worker)
        self.assertEqual(self.replay.calls, [])

    async def test_expired_receipt_is_rejected_before_replay_consumption(self):
        worker = dict(self.worker, expires_at=self.now - 1)
        with self.assertRaisesRegex(ReceiptVerificationError, "expired"):
            await self.verify(worker=worker)
        self.assertEqual(self.replay.calls, [])

    async def test_bad_signature_is_rejected_before_replay_consumption(self):
        worker_envelope, provider_envelope = self.envelopes()
        worker_envelope["signature"] = "A" * 86
        with self.assertRaises(ReceiptVerificationError):
            await verify_worker_and_cleanup_receipts(
                self.assignment, worker_envelope, provider_envelope,
                key_registry=self.registry, replay_store=self.replay, expected_provider_issuer="cloud-provider", now=self.now,
            )
        self.assertEqual(self.replay.calls, [])

    async def test_missing_trusted_key_fails_closed(self):
        registry = FakeKeyRegistry({})
        worker_envelope, provider_envelope = self.envelopes()
        with self.assertRaises(ReceiptTrustUnavailable):
            await verify_worker_and_cleanup_receipts(
                self.assignment, worker_envelope, provider_envelope,
                key_registry=registry, replay_store=self.replay, expected_provider_issuer="cloud-provider", now=self.now,
            )
        self.assertEqual(self.replay.calls, [])

    async def test_replay_store_failure_fails_closed(self):
        class BrokenReplayStore:
            async def consume_many(self, entries, *, expires_at, now):
                raise OSError("database unavailable")

        worker_envelope, provider_envelope = self.envelopes()
        with self.assertRaises(ReceiptTrustUnavailable):
            await verify_worker_and_cleanup_receipts(
                self.assignment, worker_envelope, provider_envelope,
                key_registry=self.registry, replay_store=BrokenReplayStore(), expected_provider_issuer="cloud-provider", now=self.now,
            )


    def test_receipt_json_rejects_duplicate_keys_and_non_finite_numbers(self):
        for raw in (
            b'{"payload":{"x":1,"x":2},"signature":"abc"}',
            b'{"payload":{"x":NaN},"signature":"abc"}',
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(ReceiptVerificationError):
                    parse_receipt_envelope(raw)

    def test_receipt_json_rejects_deeply_nested_non_object_envelope(self):
        raw = b"[" * 6000 + b"]" * 6000
        self.assertLessEqual(len(raw), 16 * 1024)
        with self.assertRaisesRegex(ReceiptVerificationError, "must be a JSON object"):
            parse_receipt_envelope(raw)

    def test_receipt_json_enforces_size_and_utf8(self):
        with self.assertRaisesRegex(ReceiptVerificationError, "too large"):
            parse_receipt_envelope(b" " * (16 * 1024 + 1))
        with self.assertRaisesRegex(ReceiptVerificationError, "UTF-8"):
            parse_receipt_envelope(bytes([255]))

    def test_receipt_json_parses_valid_object(self):
        self.assertEqual(
            parse_receipt_envelope(b'{"payload":{},"signature":"abc"}'),
            {"payload": {}, "signature": "abc"},
        )

    async def test_unknown_fields_are_rejected(self):
        worker = dict(self.worker, cleanup_succeeded=True)
        with self.assertRaisesRegex(ReceiptVerificationError, "fields"):
            await self.verify(worker=worker)


    def test_assignment_rejects_zero_length_authoritative_window(self):
        instant = datetime.fromtimestamp(self.now, tz=timezone.utc)
        with self.assertRaisesRegex(ValueError, "assignment identity is invalid"):
            WorkerAssignment(
                job_id="qa-job-123",
                tenant_id="tenant-alpha-01",
                attempt_count=2,
                worker_id="worker-attempt-0002",
                lease_revision=9,
                artifact_sha256="a" * 64,
                qa_profile="discord-offline-v1",
                runner_image_digest="b" * 64,
                assigned_at=instant,
                lease_deadline_at=instant,
            )


if __name__ == "__main__":
    unittest.main()
