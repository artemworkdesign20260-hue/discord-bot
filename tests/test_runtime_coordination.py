import ast
import unittest
from pathlib import Path

from runtime_coordination import allocate_order_id, ensure_order_id_sequence, insert_order_if_new, validate_order_id_sequence


class FakeConnection:
    def __init__(self, last_value=1, is_called=False, max_order_id=1000):
        self.last_value = last_value
        self.is_called = is_called
        self.max_order_id = max_order_id
        self.execute_calls = []
        self.fetchval_calls = []
        self.inserted_order_id = 1040

    async def execute(self, query, *args):
        self.execute_calls.append((query, args))
        return "OK"

    async def fetchrow(self, query, *args):
        return {"last_value": self.last_value, "is_called": self.is_called}

    async def fetchval(self, query, *args):
        self.fetchval_calls.append((query, args))
        if "ON CONFLICT (discord_message_id)" in query:
            return self.inserted_order_id
        if "MAX(order_id)" in query:
            return self.max_order_id
        if "setval" in query:
            return args[0]
        raise AssertionError(f"Unexpected query: {query}")


class FakePool:
    def __init__(self, order_id):
        self.order_id = order_id
        self.calls = []

    async def fetchval(self, query, *args):
        self.calls.append((query, args))
        return self.order_id


class OrderIdSequenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_creates_sequence_and_sets_existing_maximum_on_first_migration(self):
        connection = FakeConnection(last_value=1, is_called=False, max_order_id=1039)
        await ensure_order_id_sequence(connection)

        sql = "\n".join(query for query, _ in connection.execute_calls)
        self.assertIn("CREATE SEQUENCE IF NOT EXISTS", sql)
        self.assertIn("ALTER COLUMN order_id", sql)
        self.assertIn("OWNED BY public.grox_orders.order_id", sql)
        setval_calls = [call for call in connection.fetchval_calls if "setval" in call[0]]
        self.assertEqual(len(setval_calls), 1)
        self.assertEqual(setval_calls[0][1], (1039,))

    async def test_does_not_reset_sequence_when_unpersisted_ids_may_exist(self):
        connection = FakeConnection(last_value=1045, is_called=True, max_order_id=1039)
        await ensure_order_id_sequence(connection)

        setval_calls = [call for call in connection.fetchval_calls if "setval" in call[0]]
        self.assertEqual(setval_calls, [])

    async def test_advances_sequence_if_existing_value_is_behind_saved_orders(self):
        connection = FakeConnection(last_value=1020, is_called=True, max_order_id=1039)
        await ensure_order_id_sequence(connection)

        setval_calls = [call for call in connection.fetchval_calls if "setval" in call[0]]
        self.assertEqual(len(setval_calls), 1)
        self.assertEqual(setval_calls[0][1], (1039,))

    async def test_allocates_order_id_using_postgres_sequence(self):
        pool = FakePool(1040)
        self.assertEqual(await allocate_order_id(pool), 1040)
        self.assertIn("nextval", pool.calls[0][0])

    async def test_rejects_order_id_allocation_without_database_pool(self):
        with self.assertRaises(RuntimeError):
            await allocate_order_id(None)


    async def test_inserts_new_order_once_per_discord_message(self):
        connection = FakeConnection()
        inserted = await insert_order_if_new(
            connection,
            order_id=1040,
            discord_message_id=123456,
            client_id=789,
            status="WAITING_TZ",
            payload='{"status":"WAITING_TZ"}',
        )
        self.assertTrue(inserted)
        query, args = connection.fetchval_calls[-1]
        self.assertIn("ON CONFLICT (discord_message_id) DO NOTHING", query)
        self.assertEqual(args[:4], (1040, 123456, 789, "WAITING_TZ"))

    async def test_duplicate_discord_message_does_not_create_second_order(self):
        connection = FakeConnection()
        connection.inserted_order_id = None
        inserted = await insert_order_if_new(
            connection,
            order_id=1041,
            discord_message_id=123456,
            client_id=789,
            status="WAITING_TZ",
            payload='{"status":"WAITING_TZ"}',
        )
        self.assertFalse(inserted)


    
    
    async def test_validates_migrated_sequence_without_ddl(self):
        connection = FakeConnection(last_value=1049, is_called=True, max_order_id=1049)
        await validate_order_id_sequence(connection)
        self.assertEqual(connection.execute_calls, [])

    async def test_rejects_sequence_behind_saved_orders(self):
        connection = FakeConnection(last_value=1040, is_called=True, max_order_id=1049)
        with self.assertRaisesRegex(RuntimeError, "sequence is behind"):
            await validate_order_id_sequence(connection)

    async def test_main_database_startup_validates_order_sequence(self):
        main_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(main_path.read_text(encoding="utf-8"))
        initializer = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "initialize_database"
        )
        self.assertTrue(any(
            isinstance(node, ast.Await)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "validate_order_id_sequence"
            for node in ast.walk(initializer)
        ))


    def test_main_database_startup_validates_bot_id_migration(self):
        main_path = Path(__file__).resolve().parents[1] / "main.py"
        source = main_path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        initializer = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "initialize_database"
        )
        self.assertTrue(any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "fetchval"
            and any(
                isinstance(argument, ast.Constant)
                and isinstance(argument.value, str)
                and "information_schema.columns" in argument.value
                for argument in node.args
            )
            for node in ast.walk(initializer)
        ))
        self.assertIn(
            "2026-12-17-discord-application-identity.sql",
            source,
        )
        self.assertIn("pg_indexes", source)
        self.assertIn("grox_discord_token_reservations_bot_id_key", source)

    def test_main_database_startup_does_not_create_schema_objects(self):
        main_path = Path(__file__).resolve().parents[1] / "main.py"
        source = main_path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        initializer = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "initialize_database"
        )
        initializer_source = ast.get_source_segment(source, initializer)
        self.assertNotIn("CREATE TABLE", initializer_source)
        self.assertIn("public.grox_orders", initializer_source)
        self.assertIn("public.grox_discord_token_reservations", initializer_source)

    def test_owner_migration_revokes_excess_runtime_privileges(self):
        migration_path = Path(__file__).resolve().parents[1] / "migrations" / "001_grox_database.sql"
        migration = migration_path.read_text(encoding="utf-8")
        self.assertIn("REVOKE CREATE ON SCHEMA public FROM grox_runtime", migration)
        self.assertIn("REVOKE DELETE ON TABLE public.grox_orders FROM grox_runtime", migration)
        self.assertNotIn("GRANT USAGE, CREATE ON SCHEMA public TO grox_runtime", migration)
        self.assertIn("GRANT SELECT, INSERT, UPDATE", migration)

if __name__ == "__main__":
    unittest.main()
