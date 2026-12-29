import ast
from pathlib import Path
import unittest


class FakeConnection:
    def __init__(self):
        self.query = None

    async def execute(self, query):
        self.query = query
        return "DELETE 0"


class FakeAcquire:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakePool:
    def __init__(self):
        self.connection = FakeConnection()

    def acquire(self):
        return FakeAcquire(self.connection)


def load_release_function(pool):
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "release_orphaned_generated_discord_tokens"
    )
    module = ast.fix_missing_locations(ast.Module(
        body=[function],
        type_ignores=[],
    ))
    namespace = {"db_pool": pool, "RuntimeError": RuntimeError, "int": int}
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace[function.name]


class OrphanedTokenReservationRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_release_excludes_orders_with_github_publication_checkpoint(self):
        pool = FakePool()
        release = load_release_function(pool)

        released = await release()

        self.assertEqual(released, 0)
        query = pool.connection.query
        self.assertIn("orders.status IN ('INTERRUPTED', 'ERROR')", query)
        self.assertIn("COALESCE(orders.payload->>'render_service_name', '') = ''", query)
        self.assertIn("COALESCE(orders.payload->>'render_service_id', '') = ''", query)
        self.assertIn(
            "COALESCE(BTRIM(orders.payload->>'project_repo_path'), '') = ''",
            query,
        )
        self.assertIn(
            "COALESCE(BTRIM(orders.payload->>'project_branch'), '') = ''",
            query,
        )

    async def test_missing_database_fails_closed(self):
        release = load_release_function(None)

        with self.assertRaisesRegex(RuntimeError, "database is not initialized"):
            await release()


if __name__ == "__main__":
    unittest.main()
