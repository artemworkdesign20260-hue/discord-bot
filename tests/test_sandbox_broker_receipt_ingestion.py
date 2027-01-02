import base64
import json
import unittest
from datetime import datetime, timedelta, timezone

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from sandbox_broker_supervisor import PostgresBrokerSupervisor
from sandbox_worker_receipts import (
    ReceiptTrustUnavailable,
    ReceiptVerificationError,
    canonical_receipt_bytes,
)


class FakeSupervisorPool:
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.calls = []

    async def fetchval(self, query, *args):
        self.calls.append((query, args))
        return self.snapshot


class FakeAtomicReceiptAdapter:
    requires_atomic_evidence_persistence = True

    def __init__(self, keys):
        self.keys = keys
        self.persisted = []

    async def lookup_public_key(self, issuer, key_id, purpose):
        return self.keys.get((issuer, key_id, purpose))

    async def persist_verified_pair(self, receipt, *, expires_at, now):
        self.persisted.append((receipt, expires_at, now))
        return True


class SandboxBrokerReceiptIngestionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 2_000_000_000
        self.assigned_at = datetime.fromtimestamp(self.now - 60, tz=timezone.utc)
        self.lease_deadline_at = self.assigned_at + timedelta(minutes=10)
        self.snapshot = {
            "job_id": "job-broker-001",
            "tenant_id": "tenant-alpha-01",
            "attempt_count": 2,
            "worker_id": "worker-attempt-0002",
            "lease_revision": 9,
            "artifact_sha256": "a" * 64,
            "platform": "Discord",
            "qa_profile": "discord-offline-v1",
            "runner_image_digest": "b" * 64,
            "assigned_at": self.assigned_at.isoformat(),
            "lease_deadline_at": self.lease_deadline_at.isoformat(),
        }
        self.worker_private = Ed25519PrivateKey.generate()
        self.provider_private = Ed25519PrivateKey.generate()
        self.adapter = FakeAtomicReceiptAdapter({
            ("worker-attempt-0002", "worker-key-01", "worker-result"):
                self.public_bytes(self.worker_private),
            ("cloud-provider", "provider-key-01", "provider-cleanup"):
                self.public_bytes(self.provider_private),
        })
        self.worker = {
            "version": 1,
            "issuer": "worker-attempt-0002",
            "key_id": "worker-key-01",
            "job_id": "job-broker-001",
            "tenant_id": "tenant-alpha-01",
            "attempt_count": 2,
            "lease_revision": 9,
            "artifact_sha256": "a" * 64,
            "qa_profile": "discord-offline-v1",
            "runner_image_digest": "b" * 64,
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
            "job_id": "job-broker-001",
            "tenant_id": "tenant-alpha-01",
            "attempt_count": 2,
            "lease_revision": 9,
            "artifact_sha256": "a" * 64,
            "qa_profile": "discord-offline-v1",
            "runner_image_digest": "b" * 64,
            "worker_id": "worker-attempt-0002",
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
        return json.dumps(
            {"payload": payload, "signature": encoded},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

    def make_supervisor(self, *, adapter=None, snapshot=None):
        pool = FakeSupervisorPool(
            json.dumps(snapshot if snapshot is not None else self.snapshot)
            if snapshot is not None or self.snapshot is not None else None
        )
        supervisor = PostgresBrokerSupervisor(
            pool=pool,
            supervisor_id="supervisor-a",
            receipt_trust_adapter=adapter,
            expected_provider_issuer="cloud-provider" if adapter is not None else None,
        )
        return supervisor, pool

    async def test_ingestion_uses_authoritative_snapshot_and_atomic_adapter(self):
        supervisor, pool = self.make_supervisor(adapter=self.adapter)
        worker_envelope = self.envelope(self.worker, self.worker_private)
        provider_envelope = self.envelope(self.provider, self.provider_private)

        result = await supervisor.ingest_worker_receipts(
            job_id="job-broker-001",
            attempt_count=2,
            worker_id="worker-attempt-0002",
            lease_revision=9,
            worker_envelope=worker_envelope,
            provider_envelope=provider_envelope,
            now=self.now,
        )

        self.assertEqual(result.status, "PASSED")
        self.assertEqual(result.assignment.platform, "Discord")
        self.assertEqual(result.assignment.assigned_at, self.assigned_at)
        self.assertEqual(result.assignment.lease_deadline_at, self.lease_deadline_at)
        self.assertEqual(len(pool.calls), 1)
        self.assertIn("sandbox_broker_lookup_current_worker_assignment", pool.calls[0][0])
        self.assertEqual(len(self.adapter.persisted), 1)
        persisted, expires_at, now = self.adapter.persisted[0]
        self.assertIs(persisted, result)
        self.assertEqual(expires_at, self.now + 120)
        self.assertEqual(now, self.now)

    async def test_ingestion_refuses_adapter_without_atomic_evidence_contract(self):
        class NonAtomicAdapter:
            async def lookup_public_key(self, issuer, key_id, purpose):
                return b"k" * 32

        supervisor, pool = self.make_supervisor(adapter=NonAtomicAdapter())
        with self.assertRaises(ReceiptTrustUnavailable):
            await supervisor.ingest_worker_receipts(
                job_id="job-broker-001",
                attempt_count=2,
                worker_id="worker-attempt-0002",
                lease_revision=9,
                worker_envelope=b"{}",
                provider_envelope=b"{}",
                now=self.now,
            )
        self.assertEqual(pool.calls, [])

    async def test_ingestion_rejects_stale_assignment_before_key_lookup_or_persistence(self):
        supervisor, pool = self.make_supervisor(adapter=self.adapter, snapshot=None)
        pool.snapshot = None
        with self.assertRaisesRegex(ReceiptVerificationError, "no longer the current"):
            await supervisor.ingest_worker_receipts(
                job_id="job-broker-001",
                attempt_count=2,
                worker_id="worker-attempt-0002",
                lease_revision=9,
                worker_envelope=self.envelope(self.worker, self.worker_private),
                provider_envelope=self.envelope(self.provider, self.provider_private),
                now=self.now,
            )
        self.assertEqual(self.adapter.persisted, [])

    async def test_ingestion_rejects_malformed_envelope_before_database_lookup(self):
        supervisor, pool = self.make_supervisor(adapter=self.adapter)
        with self.assertRaises(ReceiptVerificationError):
            await supervisor.ingest_worker_receipts(
                job_id="job-broker-001",
                attempt_count=2,
                worker_id="worker-attempt-0002",
                lease_revision=9,
                worker_envelope=b'{"payload":',
                provider_envelope=b"{}",
                now=self.now,
            )
        self.assertEqual(pool.calls, [])


if __name__ == "__main__":
    unittest.main()
