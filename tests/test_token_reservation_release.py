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


class TokenReservationReleaseTests(unittest.TestCase):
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

    def test_render_request_states_retain_token_reservation_on_cancellation(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "render_creation_may_have_started"
        )
        namespace = {"Order": object}
        exec(compile(ast.Module(body=[function], type_ignores=[]), str(source_path), "exec"), namespace)
        guard = namespace["render_creation_may_have_started"]

        class Order:
            def __init__(self, state):
                self.render_creation_state = state

        for state in ("REQUESTED", "UNCERTAIN", "CREATED", "RECONCILED"):
            with self.subTest(state=state):
                self.assertTrue(guard(Order(state)))

    def test_pre_render_states_allow_token_reservation_release_on_cancellation(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "render_creation_may_have_started"
        )
        namespace = {"Order": object}
        exec(compile(ast.Module(body=[function], type_ignores=[]), str(source_path), "exec"), namespace)
        guard = namespace["render_creation_may_have_started"]

        class Order:
            def __init__(self, state):
                self.render_creation_state = state

        for state in ("NOT_STARTED", "PREPARED", "FAILED"):
            with self.subTest(state=state):
                self.assertFalse(guard(Order(state)))


if __name__ == "__main__":
    unittest.main()
