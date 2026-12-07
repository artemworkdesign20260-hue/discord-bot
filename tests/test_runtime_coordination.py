import asyncio
import unittest

from runtime_coordination import (
    GROX_INSTANCE_LOCK_ID,
    acquire_advisory_lock,
    allocate_order_id,
    ensure_order_id_sequence,
)


class FakeConnection:
    def __init__(self, lock_results=()):
        self.lock_results = list(lock_results)
        self.fetch_calls = []
        self.execute_calls = []

    async def fetchval(self, query, *args):
        self.fetch_calls.append((query, args))
        if "pg_try_advisory_lock" in query:
            return self.lock_results.pop(0)
        return 1040

    async def execute(self, query, *args):
        self.execute_calls.append((query, args))
        return "OK"


class FakePool:
    def __init__(self, order_id):
        self.order_id = order_id
        self.calls = []

    async def fetchval(self, query, *args):
        self.calls.append((query, args))
        return self.order_id


class RuntimeCoordinationTests(unittest.IsolatedAsyncioTestCase):
    async def test_acquires_advisory_lock_after_another_instance_releases_it(self):
        connection = FakeConnection([False, True])
        event = asyncio.Event()

        acquired = await acquire_advisory_lock(
            connection,
            GROX_INSTANCE_LOCK_ID,
            event,
            poll_interval=0,
        )

        self.assertTrue(acquired)
        self.assertEqual(len(connection.fetch_calls), 2)
        self.assertEqual(connection.fetch_calls[0][1], (GROX_INSTANCE_LOCK_ID,))

    async def test_stops_waiting_for_lock_when_shutdown_is_requested(self):
        connection = FakeConnection([False] * 5)
        event = asyncio.Event()
        waiter = asyncio.create_task(
            acquire_advisory_lock(connection, GROX_INSTANCE_LOCK_ID, event, 0.1)
        )
        await asyncio.sleep(0)
        event.set()

        self.assertFalse(await waiter)
        self.assertEqual(len(connection.fetch_calls), 1)

    async def test_does_not_query_lock_after_shutdown_is_already_set(self):
        connection = FakeConnection([True])
        event = asyncio.Event()
        event.set()

        self.assertFalse(
            await acquire_advisory_lock(connection, GROX_INSTANCE_LOCK_ID, event)
        )
        self.assertEqual(connection.fetch_calls, [])

    async def test_migrates_existing_order_table_to_sequence(self):
        connection = FakeConnection()
        await ensure_order_id_sequence(connection)

        sql = "\n".join(query for query, _ in connection.execute_calls)
        self.assertIn("CREATE SEQUENCE IF NOT EXISTS", sql)
        self.assertIn("ALTER COLUMN order_id", sql)
        self.assertIn("OWNED BY public.grox_orders.order_id", sql)
        self.assertEqual(len(connection.fetch_calls), 1)
        self.assertIn("setval", connection.fetch_calls[0][0])

    async def test_allocates_order_id_using_postgres_sequence(self):
        pool = FakePool(1040)
        self.assertEqual(await allocate_order_id(pool), 1040)
        self.assertIn("nextval", pool.calls[0][0])

    async def test_rejects_order_id_allocation_without_database_pool(self):
        with self.assertRaises(RuntimeError):
            await allocate_order_id(None)


if __name__ == "__main__":
    unittest.main()
