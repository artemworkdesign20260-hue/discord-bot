import unittest

from sandbox_broker_tenant import PostgresBrokerTenantClient


class FakeAcquire:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakePool:
    def __init__(self, connection):
        self.connection = connection

    def acquire(self):
        return FakeAcquire(self.connection)


class FakeConnection:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def fetchval(self, query, *args):
        self.calls.append((query, args))
        return self.response


class PostgresBrokerTenantClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_calls_tenant_bound_procedure_without_tenant_argument(self):
        connection = FakeConnection(True)
        client = PostgresBrokerTenantClient(FakePool(connection))

        result = await client.request_cancel(job_id="tenant-job-1")

        self.assertTrue(result)
        self.assertEqual(
            connection.calls,
            [(
                "SELECT public.sandbox_broker_cancel_own_job($1)",
                ("tenant-job-1",),
            )],
        )

    async def test_cancel_returns_false_for_missing_or_terminal_job(self):
        connection = FakeConnection(False)
        client = PostgresBrokerTenantClient(FakePool(connection))
        self.assertFalse(await client.request_cancel(job_id="tenant-job-2"))

    async def test_invalid_job_id_is_rejected_before_database_access(self):
        connection = FakeConnection(True)
        client = PostgresBrokerTenantClient(FakePool(connection))
        with self.assertRaises(ValueError):
            await client.request_cancel(job_id="bad job")
        self.assertEqual(connection.calls, [])

    async def test_invalid_database_response_fails_closed(self):
        connection = FakeConnection(1)
        client = PostgresBrokerTenantClient(FakePool(connection))
        with self.assertRaises(RuntimeError):
            await client.request_cancel(job_id="tenant-job-3")


if __name__ == "__main__":
    unittest.main()
