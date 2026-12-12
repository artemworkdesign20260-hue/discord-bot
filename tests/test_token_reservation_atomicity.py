import ast
import hashlib
from pathlib import Path
import unittest


class FakeConnection:
    def __init__(self):
        self.reservations = {}
        self.calls = []

    async def fetchval(self, query, fingerprint, order_id):
        self.calls.append((query, fingerprint, order_id))
        if fingerprint in self.reservations:
            return None
        self.reservations[fingerprint] = order_id
        return fingerprint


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


def load_reserve_function():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "reserve_generated_discord_token"
    )
    module = ast.Module(body=[function], type_ignores=[])
    namespace = {"hashlib": hashlib, "db_pool": None, "RuntimeError": RuntimeError}
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace


class TokenReservationAtomicityTests(unittest.IsolatedAsyncioTestCase):
    async def test_reserves_only_a_sha256_fingerprint(self):
        namespace = load_reserve_function()
        connection = FakeConnection()
        namespace["db_pool"] = FakePool(connection)
        token = "discord-token-" + "x" * 40

        reserved, fingerprint = await namespace[
            "reserve_generated_discord_token"
        ](1049, token)

        self.assertTrue(reserved)
        self.assertEqual(fingerprint, hashlib.sha256(token.encode()).hexdigest())
        self.assertNotEqual(fingerprint, token)
        query, stored_fingerprint, order_id = connection.calls[0]
        self.assertIn("ON CONFLICT (token_fingerprint) DO NOTHING", query)
        self.assertEqual(stored_fingerprint, fingerprint)
        self.assertEqual(order_id, 1049)
        self.assertNotIn(token, query)

    async def test_same_token_cannot_be_reserved_for_a_second_order(self):
        namespace = load_reserve_function()
        connection = FakeConnection()
        namespace["db_pool"] = FakePool(connection)
        reserve = namespace["reserve_generated_discord_token"]
        token = "discord-token-" + "y" * 40

        first = await reserve(1036, token)
        second = await reserve(1039, token)

        self.assertTrue(first[0])
        self.assertFalse(second[0])
        self.assertEqual(first[1], second[1])
        self.assertEqual(len(connection.reservations), 1)
        self.assertEqual(connection.reservations[first[1]], 1036)

    async def test_same_order_retry_does_not_create_a_second_reservation(self):
        namespace = load_reserve_function()
        connection = FakeConnection()
        namespace["db_pool"] = FakePool(connection)
        reserve = namespace["reserve_generated_discord_token"]
        token = "discord-token-" + "z" * 40

        first = await reserve(1049, token)
        retry = await reserve(1049, token)

        self.assertTrue(first[0])
        self.assertFalse(retry[0])
        self.assertEqual(len(connection.reservations), 1)

    async def test_different_tokens_can_be_reserved_independently(self):
        namespace = load_reserve_function()
        connection = FakeConnection()
        namespace["db_pool"] = FakePool(connection)
        reserve = namespace["reserve_generated_discord_token"]

        first = await reserve(1036, "discord-token-" + "a" * 40)
        second = await reserve(1039, "discord-token-" + "b" * 40)

        self.assertTrue(first[0])
        self.assertTrue(second[0])
        self.assertNotEqual(first[1], second[1])
        self.assertEqual(len(connection.reservations), 2)

    async def test_rejects_missing_database(self):
        namespace = load_reserve_function()
        namespace["db_pool"] = None

        with self.assertRaisesRegex(RuntimeError, "database"):
            await namespace["reserve_generated_discord_token"](1049, "x" * 40)

    async def test_rejects_short_token_before_database_write(self):
        namespace = load_reserve_function()
        connection = FakeConnection()
        namespace["db_pool"] = FakePool(connection)

        with self.assertRaisesRegex(RuntimeError, "неправильний формат"):
            await namespace["reserve_generated_discord_token"](1049, "short")

        self.assertEqual(connection.calls, [])


if __name__ == "__main__":
    unittest.main()
