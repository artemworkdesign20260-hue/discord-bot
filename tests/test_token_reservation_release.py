import ast
import asyncio
import hashlib
from pathlib import Path
import unittest


class FakeConnection:
    def __init__(self, result="DELETE 1"):
        self.result = result
        self.calls = []

    async def execute(self, query, fingerprint, order_id):
        self.calls.append((query, fingerprint, order_id))
        return self.result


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


def load_release_function():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "release_generated_discord_token"
    )
    module = ast.Module(body=[function], type_ignores=[])
    namespace = {"hashlib": hashlib, "db_pool": None}
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace


class FakeCleanupConnection:
    def __init__(self, result="DELETE 1"):
        self.result = result
        self.query = None

    async def execute(self, query):
        self.query = query
        return self.result


class TokenReservationReleaseTests(unittest.TestCase):
    def test_startup_releases_only_reservations_without_render_identity(self):
        namespace = load_release_function()
        connection = FakeCleanupConnection("DELETE 2")
        namespace["db_pool"] = FakePool(connection)
        namespace["release_orphaned_generated_discord_tokens"] = None
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "release_orphaned_generated_discord_tokens"
        )
        module = ast.Module(body=[function], type_ignores=[])
        exec(compile(module, str(source_path), "exec"), namespace)

        released = asyncio.run(namespace["release_orphaned_generated_discord_tokens"]())

        self.assertEqual(released, 2)
        self.assertIn("orders.status IN ('INTERRUPTED', 'ERROR')", connection.query)
        self.assertIn("render_service_name", connection.query)
        self.assertIn("render_service_id", connection.query)
        self.assertIn("reservations.order_id = orders.order_id", connection.query)

    def test_release_is_scoped_to_matching_fingerprint_and_order(self):
        namespace = load_release_function()
        connection = FakeConnection("DELETE 1")
        namespace["db_pool"] = FakePool(connection)
        token = "x" * 40

        released = asyncio.run(namespace["release_generated_discord_token"](1234, token))

        self.assertTrue(released)
        query, fingerprint, order_id = connection.calls[0]
        self.assertIn("token_fingerprint = $1 AND order_id = $2", query)
        self.assertEqual(fingerprint, hashlib.sha256(token.encode("utf-8")).hexdigest())
        self.assertNotEqual(fingerprint, token)
        self.assertEqual(order_id, 1234)

    def test_release_returns_false_when_no_reservation_was_deleted(self):
        namespace = load_release_function()
        connection = FakeConnection("DELETE 0")
        namespace["db_pool"] = FakePool(connection)

        released = asyncio.run(namespace["release_generated_discord_token"](1234, "x" * 40))

        self.assertFalse(released)

    def test_release_fails_closed_when_database_is_unavailable(self):
        namespace = load_release_function()
        namespace["db_pool"] = None

        with self.assertRaises(RuntimeError):
            asyncio.run(namespace["release_generated_discord_token"](1234, "x" * 40))

    def test_release_rejects_invalid_token(self):
        namespace = load_release_function()
        namespace["db_pool"] = FakePool(FakeConnection())

        with self.assertRaises(RuntimeError):
            asyncio.run(namespace["release_generated_discord_token"](1234, "short"))


if __name__ == "__main__":
    unittest.main()
