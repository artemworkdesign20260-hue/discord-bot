import unittest

from sandbox_artifact_store_postgres import PostgresArtifactObjectBackend


class FakePool:
    def __init__(self):
        self.calls = []
        self.result = None

    async def fetchval(self, query, *args):
        self.calls.append((query, args))
        return self.result


class PostgresArtifactObjectBackendTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = FakePool()
        self.backend = PostgresArtifactObjectBackend(pool=self.pool)
        self.key = "v1/" + "a" * 64
        self.payload = b"GROXQA1\x00" + b"\x00\x00\x00\x01"

    async def test_put_uses_atomic_database_function(self):
        self.pool.result = True
        self.assertTrue(await self.backend.put_if_absent(self.key, self.payload))
        query, args = self.pool.calls[-1]
        self.assertIn("sandbox_broker_put_artifact", query)
        self.assertEqual(args, (self.key, self.payload))

    async def test_put_returns_false_for_existing_immutable_key(self):
        self.pool.result = False
        self.assertFalse(await self.backend.put_if_absent(self.key, self.payload))

    async def test_put_rejects_non_boolean_database_result(self):
        self.pool.result = 1
        with self.assertRaises(RuntimeError):
            await self.backend.put_if_absent(self.key, self.payload)

    async def test_get_returns_exact_bytes(self):
        self.pool.result = self.payload
        self.assertEqual(await self.backend.get(self.key), self.payload)
        query, args = self.pool.calls[-1]
        self.assertIn("sandbox_broker_get_artifact", query)
        self.assertEqual(args, (self.key,))

    async def test_get_returns_none_for_missing_artifact(self):
        self.pool.result = None
        self.assertIsNone(await self.backend.get(self.key))

    async def test_get_rejects_non_bytes_database_result(self):
        self.pool.result = "not bytes"
        with self.assertRaises(RuntimeError):
            await self.backend.get(self.key)

    async def test_invalid_key_is_rejected_before_database_call(self):
        with self.assertRaises(ValueError):
            await self.backend.get("https://example.invalid/object")
        self.assertEqual(self.pool.calls, [])

    async def test_invalid_payload_is_rejected_before_database_call(self):
        with self.assertRaises(ValueError):
            await self.backend.put_if_absent(self.key, b"tiny")
        self.assertEqual(self.pool.calls, [])


if __name__ == "__main__":
    unittest.main()
