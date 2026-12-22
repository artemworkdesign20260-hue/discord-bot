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
    namespace = {"hashlib": hashlib, "OrderLeaseWriter": object, "db_pool": None}
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace


class FakeCleanupConnection:
    def __init__(self, result="DELETE 1"):
        self.result = result
        self.query = None

    async def execute(self, query):
        self.query = query
        return self.result


class FakeOrderWriter:
    def __init__(self, result=True):
        self.result = result
        self.calls = []

    async def release_pre_render_token_reservation(self, *, order_id, token_fingerprint):
        self.calls.append((order_id, token_fingerprint))
        return self.result


class TokenReservationReleaseTests(unittest.TestCase):
    def test_orphan_cleanup_fails_closed_without_deleting_reservations(self):
        namespace = load_release_function()
        connection = FakeCleanupConnection("DELETE 2")
        namespace["db_pool"] = FakePool(connection)
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "release_orphaned_generated_discord_tokens"
        )
        module = ast.Module(body=[function], type_ignores=[])
        exec(compile(module, str(source_path), "exec"), namespace)

        with self.assertRaisesRegex(
            RuntimeError, "cleanup is disabled until worker ownership"
        ):
            asyncio.run(namespace["release_orphaned_generated_discord_tokens"]())

        self.assertIsNone(connection.query)


    def test_release_is_scoped_to_matching_fingerprint_and_order(self):
        namespace = load_release_function()
        writer = FakeOrderWriter()
        token = "x" * 40

        released = asyncio.run(
            namespace["release_generated_discord_token"](1234, token, writer)
        )

        self.assertTrue(released)
        order_id, fingerprint = writer.calls[0]
        self.assertEqual(fingerprint, hashlib.sha256(token.encode("utf-8")).hexdigest())
        self.assertNotEqual(fingerprint, token)
        self.assertEqual(order_id, 1234)

    def test_release_returns_false_when_no_reservation_was_deleted(self):
        namespace = load_release_function()
        writer = FakeOrderWriter(result=False)

        released = asyncio.run(
            namespace["release_generated_discord_token"](1234, "x" * 40, writer)
        )

        self.assertFalse(released)

    def test_release_fails_closed_without_a_fenced_writer(self):
        namespace = load_release_function()

        with self.assertRaisesRegex(RuntimeError, "fenced order writer"):
            asyncio.run(namespace["release_generated_discord_token"](1234, "x" * 40, None))

    def test_release_rejects_invalid_token(self):
        namespace = load_release_function()
        writer = FakeOrderWriter()

        with self.assertRaises(RuntimeError):
            asyncio.run(namespace["release_generated_discord_token"](1234, "short", writer))



class FakeReservationConnection:
    def __init__(self, result="INSERT 0 1", existing_row=None):
        self.result = result
        self.existing_row = existing_row
        self.calls = []
        self.fetchrow_calls = []

    async def fetchval(self, query, fingerprint, order_id, bot_id):
        self.calls.append((query, fingerprint, order_id, bot_id))
        return fingerprint if self.result else None

    async def fetchrow(self, query, order_id):
        self.fetchrow_calls.append((query, order_id))
        return self.existing_row


def load_reserve_function():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "reserve_generated_discord_token"
    )
    module = ast.Module(body=[function], type_ignores=[])
    namespace = {"hashlib": hashlib, "db_pool": None}
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace


class TokenApplicationIdentityReservationTests(unittest.TestCase):
    def test_reservation_stores_fingerprint_and_discord_bot_id(self):
        namespace = load_reserve_function()
        connection = FakeReservationConnection()
        namespace["db_pool"] = FakePool(connection)
        token = "x" * 40
        bot_id = "123456789012345678"

        reserved, fingerprint = asyncio.run(
            namespace["reserve_generated_discord_token"](1234, token, bot_id)
        )

        self.assertTrue(reserved)
        self.assertEqual(fingerprint, hashlib.sha256(token.encode("utf-8")).hexdigest())
        query, stored_fingerprint, order_id, stored_bot_id = connection.calls[0]
        self.assertIn("token_fingerprint, order_id, bot_id", query)
        self.assertIn("ON CONFLICT DO NOTHING", query)
        self.assertEqual(stored_fingerprint, fingerprint)
        self.assertNotEqual(stored_fingerprint, token)
        self.assertEqual(order_id, 1234)
        self.assertEqual(stored_bot_id, bot_id)

    def test_duplicate_application_identity_is_rejected_by_conflict(self):
        namespace = load_reserve_function()
        connection = FakeReservationConnection(result=None)
        namespace["db_pool"] = FakePool(connection)

        reserved, _ = asyncio.run(
            namespace["reserve_generated_discord_token"](
                1235, "y" * 40, "123456789012345678"
            )
        )

        self.assertFalse(reserved)

    def test_same_order_can_reuse_exact_reserved_token_and_application(self):
        token = "x" * 40
        bot_id = "123456789012345678"
        fingerprint = hashlib.sha256(token.encode("utf-8")).hexdigest()
        namespace = load_reserve_function()
        connection = FakeReservationConnection(
            result=None,
            existing_row={"token_fingerprint": fingerprint, "bot_id": bot_id},
        )
        namespace["db_pool"] = FakePool(connection)

        reserved, returned_fingerprint = asyncio.run(
            namespace["reserve_generated_discord_token"](1234, token, bot_id)
        )

        self.assertTrue(reserved)
        self.assertEqual(returned_fingerprint, fingerprint)
        self.assertEqual(connection.fetchrow_calls[0][1], 1234)

    def test_duplicate_order_reservation_is_rejected_by_conflict(self):
        namespace = load_reserve_function()
        connection = FakeReservationConnection(
            result=None,
            existing_row={
                "token_fingerprint": "old-fingerprint",
                "bot_id": "123456789012345678",
            },
        )
        namespace["db_pool"] = FakePool(connection)

        reserved, _ = asyncio.run(
            namespace["reserve_generated_discord_token"](
                1234, "different-token-value-" * 3, "123456789012345679"
            )
        )

        self.assertFalse(reserved)
        query, _, order_id, _ = connection.calls[0]
        self.assertIn("ON CONFLICT DO NOTHING", query)
        self.assertEqual(order_id, 1234)

    def test_migration_enforces_unique_order_id_without_deleting_legacy_rows(self):
        migration_path = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "2026-12-21-token-reservation-order-uniqueness.sql"
        )
        migration = migration_path.read_text(encoding="utf-8")

        self.assertIn("GROUP BY order_id", migration)
        self.assertIn("HAVING COUNT(*) > 1", migration)
        self.assertIn("RAISE EXCEPTION", migration)
        self.assertIn(
            "ON public.grox_discord_token_reservations (order_id)",
            migration,
        )
        self.assertNotIn("DELETE FROM", migration)
        self.assertNotIn("DROP TABLE", migration)

    def test_reservation_rejects_malformed_application_id(self):
        namespace = load_reserve_function()
        namespace["db_pool"] = FakePool(FakeReservationConnection())

        with self.assertRaises(RuntimeError):
            asyncio.run(
                namespace["reserve_generated_discord_token"](
                    1236, "z" * 40, "not-a-discord-id"
                )
            )


if __name__ == "__main__":
    unittest.main()
