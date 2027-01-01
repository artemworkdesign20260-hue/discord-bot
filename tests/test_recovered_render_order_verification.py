import ast
import asyncio
from dataclasses import dataclass
import json
from pathlib import Path
import unittest


@dataclass
class FakeOrder:
    order_id: int
    discord_message_id: int
    client_id: int
    client_name: str
    thread_id: int = 0
    render_service_id: str | None = None
    deployment_url: str | None = None
    status: str = "DEPLOYMENT_RECOVERED"
    task: str = "Create a Discord bot"


class FakeThread:
    async def send(self, message):
        return None


class FakeDiscord:
    Thread = FakeThread

    class NotFound(Exception):
        pass

    class Forbidden(Exception):
        pass


class FakeConnection:
    def __init__(self, rows, execute_result="UPDATE 1"):
        self.rows = rows
        self.execute_result = execute_result
        self.executed = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def fetchval(self, query):
        self.max_query = query
        maximum = max((row["order_id"] for row in self.rows), default=None)
        self.rows.extend(getattr(self, "rows_after_snapshot", []))
        return maximum

    async def fetch(self, query, last_order_id, max_order_id):
        self.fetch_query = query
        self.fetch_pages = getattr(self, "fetch_pages", [])
        self.fetch_pages.append((last_order_id, max_order_id))
        return [
            row for row in self.rows
            if last_order_id < row["order_id"] <= max_order_id
            and row.get("status", "DEPLOYMENT_RECOVERED") == "DEPLOYMENT_RECOVERED"
        ][:100]

    async def execute(self, query, order_id):
        self.executed.append((query, order_id))
        return self.execute_result


class FakePool:
    def __init__(self, rows, execute_result="UPDATE 1"):
        self.connection = FakeConnection(rows, execute_result)

    def acquire(self):
        return self.connection


class FakeBot:
    def __init__(self, channel=None, error=None):
        self.channel = channel or FakeThread()
        self.error = error
        self.fetched = []

    async def fetch_channel(self, channel_id):
        self.fetched.append(channel_id)
        if self.error:
            raise self.error
        return self.channel


def load_verification_function(namespace):
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "verify_recovered_render_orders"
    )
    module = ast.Module(
        body=[
            ast.ImportFrom(
                module="__future__",
                names=[ast.alias(name="annotations")],
                level=0,
            ),
            function,
        ],
        type_ignores=[],
    )
    exec(compile(ast.fix_missing_locations(module), str(source_path), "exec"), namespace)
    return namespace[function.name]


def valid_row(**overrides):
    payload = {
        "order_id": 3001,
        "discord_message_id": 4001,
        "client_id": 5001,
        "client_name": "owner",
        "thread_id": 6001,
        "render_service_id": "srv_generated_1",
        "deployment_url": "https://generated.example.onrender.com",
        "status": "DEPLOYMENT_RECOVERED",
    }
    row = {"order_id": 3001, "payload": payload, "bot_id": "123456789012345678"}
    row.update(overrides)
    return row


class RecoveredRenderOrderVerificationTests(unittest.IsolatedAsyncioTestCase):
    def make_namespace(self, rows, *, ready=True, channel=None, fetch_error=None,
                       readiness=True, execute_result="UPDATE 1"):
        pool = FakePool(rows, execute_result)
        bot = FakeBot(channel, fetch_error)
        readiness_calls = []
        notifications = []

        async def wait_ready(url, thread, **kwargs):
            readiness_calls.append((url, kwargs))
            return readiness

        async def notify(thread, message):
            notifications.append(message)

        namespace = {
            "asyncio": asyncio,
            "json": json,
            "Order": FakeOrder,
            "discord": FakeDiscord,
            "db_pool": pool,
            "discord_ready": ready,
            "recovered_order_verification_lock": asyncio.Lock(),
            "bot": bot,
            "wait_for_generated_service_ready": wait_ready,
            "notify_order_progress": notify,
            "completed_message": lambda order: f"completed {order.order_id}",
            "is_bot2_project": lambda task: "bot 2" in task.lower(),
        }
        function = load_verification_function(namespace)
        return function, pool, bot, readiness_calls, notifications

    async def test_missing_reserved_bot_id_fails_closed(self):
        function, pool, bot, calls, _notifications = self.make_namespace([
            valid_row(bot_id=None)
        ])

        await function()

        self.assertEqual(bot.fetched, [])
        self.assertEqual(calls, [])
        self.assertEqual(pool.connection.executed, [])

    async def test_missing_discord_thread_does_not_complete_order(self):
        function, pool, bot, calls, _notifications = self.make_namespace(
            [valid_row()], fetch_error=FakeDiscord.NotFound()
        )

        await function()

        self.assertEqual(bot.fetched, [6001])
        self.assertEqual(calls, [])
        self.assertEqual(pool.connection.executed, [])

    async def test_unconfirmed_gateway_does_not_complete_order(self):
        function, pool, _bot, calls, _notifications = self.make_namespace(
            [valid_row()], readiness=False
        )

        await function()

        self.assertEqual(calls[0][1]["expected_bot_id"], "123456789012345678")
        self.assertEqual(pool.connection.executed, [])

    async def test_completes_only_after_matching_bot_readiness(self):
        function, pool, bot, calls, notifications = self.make_namespace(
            [valid_row()], readiness=True
        )

        await function()

        self.assertEqual(bot.fetched, [6001])
        self.assertEqual(calls[0][0], "https://generated.example.onrender.com")
        self.assertTrue(calls[0][1]["require_discord_ready"])
        self.assertEqual(calls[0][1]["expected_bot_id"], "123456789012345678")
        self.assertEqual(len(pool.connection.executed), 1)
        self.assertIn("status = 'DEPLOYMENT_RECOVERED'", pool.connection.executed[0][0])
        self.assertEqual(pool.connection.executed[0][1], 3001)
        self.assertEqual(notifications, ["completed 3001"])

    async def test_recovered_bot2_uses_health_endpoint(self):
        row = valid_row()
        row["payload"]["task"] = "Create Bot 2"
        function, _pool, _bot, calls, _notifications = self.make_namespace(
            [row], readiness=True
        )

        await function()

        self.assertEqual(calls[0][1]["health_path"], "/health")

    async def test_verification_paginates_all_pages_and_honors_snapshot_bound(self):
        rows = []
        for order_id in range(1, 206):
            row = valid_row()
            row["order_id"] = order_id
            row["payload"]["order_id"] = order_id
            if order_id <= 100:
                row["bot_id"] = None
            rows.append(row)

        function, pool, _bot, calls, _notifications = self.make_namespace(rows)
        late_row = valid_row()
        late_row["order_id"] = 206
        late_row["payload"]["order_id"] = 206
        pool.connection.rows_after_snapshot = [late_row]

        await function()

        self.assertEqual(
            pool.connection.fetch_pages,
            [(0, 205), (100, 205), (200, 205)],
        )
        self.assertEqual(len(calls), 105)
        self.assertTrue(all(
            call[0] == "https://generated.example.onrender.com"
            for call in calls
        ))
        self.assertNotIn(206, [
            order_id for _query, order_id in pool.connection.executed
        ])

    async def test_does_not_complete_if_order_status_changed_concurrently(self):
        function, pool, _bot, _calls, notifications = self.make_namespace(
            [valid_row()], readiness=True, execute_result="UPDATE 0"
        )

        await function()

        self.assertEqual(pool.connection.executed[0][1], 3001)
        self.assertEqual(notifications, [])


if __name__ == "__main__":
    unittest.main()
