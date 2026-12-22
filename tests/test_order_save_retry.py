import ast
import asyncio
from dataclasses import dataclass, asdict
import json
from pathlib import Path
from types import SimpleNamespace
import unittest


@dataclass
class OrderFixture:
    order_id: int = 101
    discord_message_id: int = 202
    client_id: int = 303
    status: str = "IN_PROGRESS"


class FakePool:
    def __init__(self, acquire_errors=()):
        self.acquire_errors = list(acquire_errors)
        self.acquire_calls = 0
        self.release_calls = 0
        self.connection = object()

    async def acquire(self):
        self.acquire_calls += 1
        if self.acquire_errors:
            raise self.acquire_errors.pop(0)
        return self.connection

    async def release(self, connection):
        if connection is not self.connection:
            raise AssertionError("unexpected connection released")
        self.release_calls += 1


def load_save_order():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "save_order"
    )
    module = ast.Module(body=[function], type_ignores=[])
    namespace = {
        "Order": OrderFixture,
        "asdict": asdict,
        "json": json,
        "asyncio": SimpleNamespace(
            CancelledError=asyncio.CancelledError,
            sleep=lambda _delay: asyncio.sleep(0),
        ),
        "persist_legacy_order_snapshot": None,
        "db_pool": None,
    }
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace


class SaveOrderRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_retries_only_connection_acquisition_before_sql(self):
        namespace = load_save_order()
        pool = FakePool([OSError("pool temporarily unavailable"), OSError("pool busy")])
        persisted = []

        async def persist(connection, **kwargs):
            persisted.append((connection, kwargs))
            return "saved"

        namespace["db_pool"] = pool
        namespace["persist_legacy_order_snapshot"] = persist

        result = await namespace["save_order"](OrderFixture())

        self.assertEqual(result, "saved")
        self.assertEqual(pool.acquire_calls, 3)
        self.assertEqual(pool.release_calls, 1)
        self.assertEqual(len(persisted), 1)
        self.assertEqual(persisted[0][1]["order_id"], 101)

    async def test_does_not_retry_ambiguous_sql_timeout(self):
        namespace = load_save_order()
        pool = FakePool()
        calls = 0

        async def persist(connection, **kwargs):
            nonlocal calls
            calls += 1
            # Simulate the connection dropping after PostgreSQL may have
            # committed the statement but before the client receives its tag.
            raise TimeoutError("response lost after submission")

        namespace["db_pool"] = pool
        namespace["persist_legacy_order_snapshot"] = persist

        with self.assertRaisesRegex(TimeoutError, "response lost"):
            await namespace["save_order"](OrderFixture())

        self.assertEqual(pool.acquire_calls, 1)
        self.assertEqual(pool.release_calls, 1)
        self.assertEqual(calls, 1)

    async def test_does_not_retry_unrecognized_sql_outcome(self):
        namespace = load_save_order()
        pool = FakePool()
        calls = 0

        async def persist(connection, **kwargs):
            nonlocal calls
            calls += 1
            raise RuntimeError("unexpected command tag")

        namespace["db_pool"] = pool
        namespace["persist_legacy_order_snapshot"] = persist

        with self.assertRaisesRegex(RuntimeError, "unexpected command tag"):
            await namespace["save_order"](OrderFixture())

        self.assertEqual(pool.acquire_calls, 1)
        self.assertEqual(pool.release_calls, 1)
        self.assertEqual(calls, 1)

    async def test_preserves_cancellation_during_connection_acquisition(self):
        namespace = load_save_order()
        pool = FakePool([asyncio.CancelledError()])
        namespace["db_pool"] = pool

        with self.assertRaises(asyncio.CancelledError):
            await namespace["save_order"](OrderFixture())

        self.assertEqual(pool.acquire_calls, 1)
        self.assertEqual(pool.release_calls, 0)


if __name__ == "__main__":
    unittest.main()
