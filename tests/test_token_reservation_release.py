import ast
import asyncio
import hashlib
from pathlib import Path
import unittest
import uuid

from discord_token_reservations import release_discord_token_under_lease, reserve_discord_token_under_lease


class FakeTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakeConnection:
    def __init__(self, result="DELETE 1"):
        self.result = result
        self.calls = []

    def transaction(self):
        return FakeTransaction()

    async def fetchval(self, query, *args):
        self.calls.append((query, args))
        normalized = " ".join(query.split()).upper()
        if "SELECT ORDER_ID" in normalized and "FOR UPDATE" in normalized:
            return args[0]
        if "SELECT 1" in normalized and "FROM PUBLIC.GROX_ORDERS" in normalized:
            return 1
        if "DELETE FROM PUBLIC.GROX_DISCORD_TOKEN_RESERVATIONS" in normalized:
            return args[0] if self.result.endswith(" 1") else None
        if "INSERT INTO PUBLIC.GROX_DISCORD_TOKEN_RESERVATIONS" in normalized:
            return args[0] if self.result else None
        return None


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
    namespace = {"hashlib": hashlib, "db_pool": None, "release_discord_token_under_lease": release_discord_token_under_lease}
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
        connection = FakeConnection("DELETE 1")
        namespace["db_pool"] = FakePool(connection)
        token = "x" * 40
        owner_id = __import__("uuid").uuid4()
        lease = type("Lease", (), {"order_id": 1234, "owner_id": owner_id, "generation": 7})()

        released = asyncio.run(namespace["release_generated_discord_token"](1234, token, lease))

        self.assertTrue(released)
        query, args = next(call for call in connection.calls if "DELETE FROM" in call[0])
        fingerprint, order_id, stored_owner, generation = args
        self.assertIn("orders.lease_owner = $3", query)
        self.assertIn("orders.lease_generation = $4", query)
        self.assertIn("orders.lease_expires_at > clock_timestamp()", query)
        self.assertEqual(fingerprint, hashlib.sha256(token.encode("utf-8")).hexdigest())
        self.assertNotEqual(fingerprint, token)
        self.assertEqual(order_id, 1234)
        self.assertEqual(stored_owner, owner_id)
        self.assertEqual(generation, 7)

    def test_release_rejects_mismatched_lease_before_database(self):
        namespace = load_release_function()
        connection = FakeConnection()
        namespace["db_pool"] = FakePool(connection)
        lease = type("Lease", (), {
            "order_id": 9999,
            "owner_id": __import__("uuid").uuid4(),
            "generation": 7,
        })()

        with self.assertRaisesRegex(ValueError, "matching order lease"):
            asyncio.run(
                namespace["release_generated_discord_token"](
                    1234, "x" * 40, lease
                )
            )
        self.assertEqual(connection.calls, [])

    def test_release_returns_false_when_no_reservation_was_deleted(self):
        namespace = load_release_function()
        connection = FakeConnection("DELETE 0")
        namespace["db_pool"] = FakePool(connection)
        lease = type("Lease", (), {"order_id": 1234, "owner_id": __import__("uuid").uuid4(), "generation": 7})()

        released = asyncio.run(namespace["release_generated_discord_token"](1234, "x" * 40, lease))

        self.assertFalse(released)

    def test_release_fails_closed_when_database_is_unavailable(self):
        namespace = load_release_function()
        namespace["db_pool"] = None

        with self.assertRaises(RuntimeError):
            lease = type("Lease", (), {"order_id": 1234, "owner_id": __import__("uuid").uuid4(), "generation": 7})()
            asyncio.run(namespace["release_generated_discord_token"](1234, "x" * 40, lease))

    def test_release_rejects_invalid_token(self):
        namespace = load_release_function()
        namespace["db_pool"] = FakePool(FakeConnection())

        with self.assertRaises(ValueError):
            lease = type("Lease", (), {"order_id": 1234, "owner_id": __import__("uuid").uuid4(), "generation": 7})()
            asyncio.run(namespace["release_generated_discord_token"](1234, "short", lease))



class FakeReservationConnection(FakeConnection):
    def __init__(self, result="INSERT 0 1"):
        super().__init__(result)


def load_reserve_function():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "reserve_generated_discord_token"
    )
    module = ast.Module(body=[function], type_ignores=[])
    namespace = {"hashlib": hashlib, "db_pool": None, "reserve_discord_token_under_lease": reserve_discord_token_under_lease}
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
            namespace["reserve_generated_discord_token"](1234, token, bot_id, type("Lease", (), {"order_id": 1234, "owner_id": uuid.uuid4(), "generation": 7})())
        )

        self.assertTrue(reserved)
        self.assertEqual(fingerprint, hashlib.sha256(token.encode("utf-8")).hexdigest())
        query, args = next(call for call in connection.calls if "INSERT INTO" in call[0])
        stored_fingerprint, order_id, stored_bot_id = args[:3]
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
                1235, "y" * 40, "123456789012345678", type("Lease", (), {"order_id": 1235, "owner_id": uuid.uuid4(), "generation": 7})()
            )
        )

        self.assertFalse(reserved)

    def test_duplicate_order_reservation_is_rejected_by_conflict(self):
        namespace = load_reserve_function()
        connection = FakeReservationConnection(result=None)
        namespace["db_pool"] = FakePool(connection)

        reserved, _ = asyncio.run(
            namespace["reserve_generated_discord_token"](
                1234, "different-token-value-" * 3, "123456789012345679", type("Lease", (), {"order_id": 1234, "owner_id": uuid.uuid4(), "generation": 7})()
            )
        )

        self.assertFalse(reserved)
        query, args = next(call for call in connection.calls if "INSERT INTO" in call[0])
        order_id = args[1]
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

        with self.assertRaises(ValueError):
            asyncio.run(
                namespace["reserve_generated_discord_token"](
                    1236, "z" * 40, "not-a-discord-id", type("Lease", (), {"order_id": 1236, "owner_id": uuid.uuid4(), "generation": 7})()
                )
            )


class TokenReservationStartupGuardTests(unittest.TestCase):
    def test_startup_requires_unique_order_id_reservation_index(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        initialize = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "initialize_database"
        )
        source = ast.get_source_segment(
            source_path.read_text(encoding="utf-8"), initialize
        )
        self.assertIn("grox_discord_token_reservations_order_id_key", source)
        self.assertIn("unique order_id reservation index", source)
        self.assertIn("grox_discord_token_reservations_bot_id_key", source)
        self.assertIn("unique bot_id reservation index", source)
        self.assertGreaterEqual(source.count("index_metadata.indisunique"), 2)
        self.assertGreaterEqual(source.count("index_metadata.indisvalid"), 2)
        self.assertGreaterEqual(source.count("index_metadata.indisready"), 2)
        self.assertIn("index_metadata.indpred IS NULL", source)
        self.assertIn("index_metadata.indpred IS NOT NULL", source)
        self.assertIn("pg_get_expr(index_metadata.indpred, index_metadata.indrelid)", source)
        self.assertIn("= '(bot_id IS NOT NULL)'", source)
        self.assertGreaterEqual(source.count("index_metadata.indnkeyatts = 1"), 2)
        self.assertIn(
            "2026-12-17-discord-application-identity.sql", source
        )
        self.assertIn(
            "2026-12-21-token-reservation-order-uniqueness.sql", source
        )


if __name__ == "__main__":
    unittest.main()
