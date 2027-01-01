import time
import unittest

from sandbox_broker_postgres import PostgresBrokerAuthAdapters
from sandbox_broker_protocol import QAJobSubmission


class FakePool:
    def __init__(self):
        self.row = None
        self.scalar = True
        self.calls = []

    async def fetchrow(self, query, *args):
        self.calls.append((query, args))
        return self.row

    async def fetchval(self, query, *args):
        self.calls.append((query, args))
        return self.scalar


class FakeKMS:
    def __init__(self):
        self.calls = []
        self.secret = b"s" * 32

    async def decrypt(self, **kwargs):
        self.calls.append(kwargs)
        return self.secret


class PostgresBrokerAuthAdaptersTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = FakePool()
        self.kms = FakeKMS()
        self.adapters = PostgresBrokerAuthAdapters(pool=self.pool, kms=self.kms)
        self.pool.row = {
            "tenant_id": "tenant-alpha-01",
            "encrypted_secret": b"e" * 48,
            "encryption_key_ref": "kms/key/version/1",
            "credential_version": 1,
        }

    async def test_credential_lookup_decrypts_with_bound_context(self):
        result = await self.adapters.credential_lookup("broker-key-001")
        self.assertEqual(result, (self.kms.secret, "tenant-alpha-01", 1))
        query, args = self.pool.calls[-1]
        self.assertIn("sandbox_broker_get_credential", query)
        self.assertEqual(args, ("broker-key-001",))
        context = self.kms.calls[-1]["encryption_context"]
        self.assertEqual(context["key_id"], "broker-key-001")
        self.assertEqual(context["tenant_id"], "tenant-alpha-01")
        self.assertEqual(context["credential_version"], "1")

    async def test_unknown_credential_returns_none_without_kms(self):
        self.pool.row = None
        self.assertIsNone(await self.adapters.credential_lookup("broker-key-001"))
        self.assertEqual(self.kms.calls, [])

    async def test_invalid_key_id_rejected_before_database(self):
        self.assertIsNone(await self.adapters.credential_lookup("../bad"))
        self.assertEqual(self.pool.calls, [])

    async def test_invalid_registry_record_fails_closed(self):
        self.pool.row["credential_version"] = True
        with self.assertRaises(RuntimeError):
            await self.adapters.credential_lookup("broker-key-001")
        self.assertEqual(self.kms.calls, [])

    async def test_short_decrypted_secret_fails_closed(self):
        self.kms.secret = b"short"
        with self.assertRaises(RuntimeError):
            await self.adapters.credential_lookup("broker-key-001")

    async def test_nonce_consumption_uses_atomic_database_function(self):
        self.pool.scalar = True
        accepted = await self.adapters.consume_nonce(
            "broker-key-001", "abcdefghijklmnopqrstuv", 1, int(time.time()) + 600
        )
        self.assertTrue(accepted)
        query, args = self.pool.calls[-1]
        self.assertIn("sandbox_broker_consume_nonce", query)
        self.assertEqual(args[0:3], ("broker-key-001", "abcdefghijklmnopqrstuv", 1))

    async def test_replayed_nonce_returns_false(self):
        self.pool.scalar = False
        self.assertFalse(await self.adapters.consume_nonce(
            "broker-key-001", "abcdefghijklmnopqrstuv", 1, 1893456000
        ))

    async def test_invalid_nonce_rejected_before_database(self):
        with self.assertRaises(ValueError):
            await self.adapters.consume_nonce("broker-key-001", "short", 1, 1893456000)
        self.assertEqual(self.pool.calls, [])

    async def test_invalid_credential_version_rejected_before_database(self):
        with self.assertRaises(ValueError):
            await self.adapters.consume_nonce(
                "broker-key-001", "abcdefghijklmnopqrstuv", True, 1893456000
            )
        self.assertEqual(self.pool.calls, [])

    async def test_invalid_database_nonce_result_fails_closed(self):
        self.pool.scalar = 1
        with self.assertRaises(RuntimeError):
            await self.adapters.consume_nonce(
                "broker-key-001", "abcdefghijklmnopqrstuv", 1, 1893456000
            )


    async def test_enqueue_binds_authenticated_tenant_and_submission_fields(self):
        submission = QAJobSubmission(
            idempotency_key="idempotency-key-0001",
            artifact_ref="sha256:" + "a" * 64,
            artifact_sha256="a" * 64,
            platform="Discord",
            qa_profile="discord-offline-v1",
            deadline_seconds=300,
            max_attempts=2,
        )
        self.pool.scalar = {
            "job_id": "job-broker-001",
            "state": "QUEUED",
            "artifact_sha256": "a" * 64,
        }
        result = await self.adapters.enqueue_job("tenant-alpha-01", submission)
        self.assertEqual(result["state"], "QUEUED")
        query, args = self.pool.calls[-1]
        self.assertIn("sandbox_broker_enqueue_job", query)
        self.assertEqual(args, (
            "idempotency-key-0001", "tenant-alpha-01", "a" * 64, 300, 2
        ))

    async def test_enqueue_rejects_mismatched_digest_result(self):
        submission = QAJobSubmission(
            idempotency_key="idempotency-key-0001",
            artifact_ref="sha256:" + "a" * 64,
            artifact_sha256="a" * 64,
            platform="Discord",
            qa_profile="discord-offline-v1",
        )
        self.pool.scalar = {
            "job_id": "job-broker-001",
            "state": "QUEUED",
            "artifact_sha256": "b" * 64,
        }
        with self.assertRaises(RuntimeError):
            await self.adapters.enqueue_job("tenant-alpha-01", submission)

    async def test_enqueue_rejects_invalid_tenant_before_database(self):
        submission = QAJobSubmission(
            idempotency_key="idempotency-key-0001",
            artifact_ref="sha256:" + "a" * 64,
            artifact_sha256="a" * 64,
            platform="Discord",
            qa_profile="discord-offline-v1",
        )
        with self.assertRaises(ValueError):
            await self.adapters.enqueue_job("../tenant", submission)
        self.assertEqual(self.pool.calls, [])


if __name__ == "__main__":
    unittest.main()
