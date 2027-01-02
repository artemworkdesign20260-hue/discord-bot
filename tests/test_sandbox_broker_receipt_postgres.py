import json
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sandbox_broker_receipt_postgres import PostgresReceiptTrustAdapters
from sandbox_worker_receipts import WorkerAssignment


class FakeReceiptPool:
    def __init__(self, public_key=b"k" * 32, consume_result=True, error=None):
        self.public_key = public_key
        self.consume_result = consume_result
        self.error = error
        self.calls = []

    async def fetchval(self, query, *args):
        self.calls.append((query, args))
        if self.error:
            raise self.error
        if "sandbox_broker_lookup_receipt_key" in query:
            return self.public_key
        if "sandbox_broker_consume_receipt_nonces" in query:
            return self.consume_result
        if "sandbox_broker_persist_verified_receipt_pair" in query:
            return self.consume_result
        raise AssertionError("Unexpected SQL function.")


class PostgresReceiptTrustAdapterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.entries = (
            ("worker-result", "worker-attempt-0002", "worker-key-01", "workerReceiptNonce_123456"),
            ("provider-cleanup", "cloud-provider", "provider-key-01", "providerCleanupNonce_123456"),
        )

    async def test_lookup_returns_only_valid_raw_ed25519_key(self):
        pool = FakeReceiptPool()
        adapter = PostgresReceiptTrustAdapters(pool=pool)
        result = await adapter.lookup_public_key("worker-attempt-0002", "worker-key-01", "worker-result")
        self.assertEqual(result, b"k" * 32)
        self.assertEqual(pool.calls[0][1], ("worker-result", "worker-attempt-0002", "worker-key-01"))

    async def test_lookup_rejects_malformed_identity_without_database_call(self):
        pool = FakeReceiptPool()
        adapter = PostgresReceiptTrustAdapters(pool=pool)
        self.assertIsNone(await adapter.lookup_public_key("bad", "key", "worker-result"))
        self.assertEqual(pool.calls, [])

    async def test_lookup_rejects_invalid_public_key_material(self):
        adapter = PostgresReceiptTrustAdapters(pool=FakeReceiptPool(public_key=b"short"))
        with self.assertRaisesRegex(RuntimeError, "invalid key material"):
            await adapter.lookup_public_key("worker-attempt-0002", "worker-key-01", "worker-result")

    async def test_consume_many_passes_two_distinct_receipts_atomically(self):
        pool = FakeReceiptPool(consume_result=True)
        adapter = PostgresReceiptTrustAdapters(pool=pool)
        result = await adapter.consume_many(self.entries, expires_at=2_000_000_100, now=2_000_000_000)
        self.assertIs(result, True)
        query, args = pool.calls[0]
        self.assertIn("sandbox_broker_consume_receipt_nonces", query)
        self.assertEqual(json.loads(args[0]), [
            {"purpose": "worker-result", "issuer": "worker-attempt-0002", "key_id": "worker-key-01", "receipt_id": "workerReceiptNonce_123456"},
            {"purpose": "provider-cleanup", "issuer": "cloud-provider", "key_id": "provider-key-01", "receipt_id": "providerCleanupNonce_123456"},
        ])
        self.assertEqual(args[1], datetime.fromtimestamp(2_000_000_100, tz=timezone.utc))

    async def test_replay_returns_false(self):
        adapter = PostgresReceiptTrustAdapters(pool=FakeReceiptPool(consume_result=False))
        self.assertIs(await adapter.consume_many(self.entries, expires_at=2_000_000_100, now=2_000_000_000), False)

    async def test_duplicate_or_malformed_entries_are_rejected_before_database(self):
        pool = FakeReceiptPool()
        adapter = PostgresReceiptTrustAdapters(pool=pool)
        with self.assertRaises(ValueError):
            await adapter.consume_many((self.entries[0], self.entries[0]), expires_at=2_000_000_100, now=2_000_000_000)
        with self.assertRaises(ValueError):
            await adapter.consume_many((("unknown", "issuer", "key-id", "receiptId_123456789012"), self.entries[1]), expires_at=2_000_000_100, now=2_000_000_000)
        self.assertEqual(pool.calls, [])

    async def test_consume_requires_one_worker_and_one_provider_receipt(self):
        pool = FakeReceiptPool()
        adapter = PostgresReceiptTrustAdapters(pool=pool)
        worker_only = (
            self.entries[0],
            ("worker-result", "worker-attempt-0003", "worker-key-02", "workerReceiptNonce_abcdef"),
        )
        provider_only = (
            self.entries[1],
            ("provider-cleanup", "cloud-provider-2", "provider-key-02", "providerCleanupNonce_abcdef"),
        )
        with self.assertRaisesRegex(ValueError, "one Worker and one provider"):
            await adapter.consume_many(worker_only, expires_at=2_000_000_100, now=2_000_000_000)
        with self.assertRaisesRegex(ValueError, "one Worker and one provider"):
            await adapter.consume_many(provider_only, expires_at=2_000_000_100, now=2_000_000_000)
        self.assertEqual(pool.calls, [])

    async def test_unhashable_purpose_is_rejected_without_database_call(self):
        pool = FakeReceiptPool()
        adapter = PostgresReceiptTrustAdapters(pool=pool)
        self.assertIsNone(await adapter.lookup_public_key("issuer", "key-id", []))
        invalid = (([], "issuer", "key-id", "receiptNonce_123456789012"), self.entries[1])
        with self.assertRaises(ValueError):
            await adapter.consume_many(invalid, expires_at=2_000_000_100, now=2_000_000_000)
        self.assertEqual(pool.calls, [])

    async def test_database_outage_is_reported_without_fallback(self):
        adapter = PostgresReceiptTrustAdapters(pool=FakeReceiptPool(error=OSError("offline")))
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            await adapter.lookup_public_key("worker-attempt-0002", "worker-key-01", "worker-result")
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            await adapter.consume_many(self.entries, expires_at=2_000_000_100, now=2_000_000_000)


    async def test_persist_verified_pair_calls_single_atomic_database_function(self):
        pool = FakeReceiptPool(consume_result=True)
        adapter = PostgresReceiptTrustAdapters(pool=pool)
        assigned_at = datetime.now(timezone.utc)
        assignment = WorkerAssignment(
            job_id="qa-job-123",
            tenant_id="tenant-alpha-01",
            attempt_count=2,
            worker_id="worker-attempt-0002",
            lease_revision=9,
            artifact_sha256="a" * 64,
            qa_profile="discord-offline-v1",
            runner_image_digest="b" * 64,
            platform="Discord",
            assigned_at=assigned_at,
            lease_deadline_at=assigned_at + timedelta(minutes=10),
        )
        verified = SimpleNamespace(
            assignment=assignment,
            worker_payload_canonical_json=b'{"worker":"signed"}',
            worker_signature_bytes=b"w" * 64,
            provider_payload_canonical_json=b'{"provider":"signed"}',
            provider_signature_bytes=b"p" * 64,
        )
        accepted = await adapter.persist_verified_pair(
            verified, expires_at=2_000_000_100, now=2_000_000_000
        )
        self.assertIs(accepted, True)
        query, args = pool.calls[0]
        self.assertIn("sandbox_broker_persist_verified_receipt_pair", query)
        snapshot = json.loads(args[0])
        self.assertEqual(snapshot["job_id"], "qa-job-123")
        self.assertEqual(snapshot["worker_id"], "worker-attempt-0002")
        self.assertEqual(snapshot["platform"], "Discord")
        self.assertEqual(datetime.fromisoformat(snapshot["assigned_at"]), assigned_at)
        self.assertEqual(args[1:5], (
            b'{"worker":"signed"}', b"w" * 64,
            b'{"provider":"signed"}', b"p" * 64,
        ))
        self.assertEqual(args[5], datetime.fromtimestamp(2_000_000_100, tz=timezone.utc))

    async def test_persist_verified_pair_rejects_incomplete_assignment_without_database_call(self):
        pool = FakeReceiptPool()
        adapter = PostgresReceiptTrustAdapters(pool=pool)
        assignment = WorkerAssignment(
            job_id="qa-job-123",
            tenant_id="tenant-alpha-01",
            attempt_count=2,
            worker_id="worker-attempt-0002",
            lease_revision=9,
            artifact_sha256="a" * 64,
            qa_profile="discord-offline-v1",
            runner_image_digest="b" * 64,
        )
        verified = SimpleNamespace(
            assignment=assignment,
            worker_payload_canonical_json=b'{}',
            worker_signature_bytes=b"w" * 64,
            provider_payload_canonical_json=b'{}',
            provider_signature_bytes=b"p" * 64,
        )
        with self.assertRaisesRegex(ValueError, "snapshot is incomplete"):
            await adapter.persist_verified_pair(
                verified, expires_at=2_000_000_100, now=2_000_000_000
            )
        self.assertEqual(pool.calls, [])


    async def test_persist_verified_pair_rejects_zero_length_assignment_window(self):
        pool = FakeReceiptPool()
        adapter = PostgresReceiptTrustAdapters(pool=pool)
        instant = datetime.now(timezone.utc)
        assignment = SimpleNamespace(
            job_id="qa-job-123",
            tenant_id="tenant-alpha-01",
            attempt_count=2,
            worker_id="worker-attempt-0002",
            lease_revision=9,
            artifact_sha256="a" * 64,
            qa_profile="discord-offline-v1",
            runner_image_digest="b" * 64,
            platform="Discord",
            assigned_at=instant,
            lease_deadline_at=instant,
        )
        verified = SimpleNamespace(
            assignment=assignment,
            worker_payload_canonical_json=b'{}',
            worker_signature_bytes=b"w" * 64,
            provider_payload_canonical_json=b'{}',
            provider_signature_bytes=b"p" * 64,
        )
        with self.assertRaisesRegex(ValueError, "snapshot is incomplete"):
            await adapter.persist_verified_pair(
                verified, expires_at=2_000_000_100, now=2_000_000_000
            )
        self.assertEqual(pool.calls, [])



if __name__ == "__main__":
    unittest.main()
