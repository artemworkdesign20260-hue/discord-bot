import ast
import asyncio
from dataclasses import dataclass
from pathlib import Path
import unittest


@dataclass
class FakeOrder:
    order_id: int = 42
    discord_message_id: int = 12
    client_id: int = 13
    client_name: str = "owner"
    thread_id: int = 99
    status: str = "COMPLETED"


class FakeMessage:
    def __init__(self, content, message_id=777):
        self.content = content
        self.id = message_id


class FakeThread:
    def __init__(self, history=(), send_error=None):
        self.messages = list(history)
        self.send_error = send_error
        self.sent = []

    async def history(self, limit=100):
        for message in self.messages[:limit]:
            yield message

    async def send(self, message):
        if self.send_error:
            raise self.send_error
        self.sent.append(message)
        result = FakeMessage(message, 888)
        self.messages.insert(0, result)
        return result


class FakeConnection:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.executed = []
        self.fetch_query = ""

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, query, *args):
        self.executed.append((query, args))
        return "UPDATE 0" if getattr(self, "no_update", False) else "UPDATE 1"

    async def fetch(self, query, *args):
        self.fetch_query = query
        return self.rows


class FakePool:
    def __init__(self, rows=()):
        self.connection = FakeConnection(rows)

    def acquire(self):
        return self.connection


def load_function(name, namespace):
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name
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
    return namespace[name]


class CompletionNotificationOutboxTests(unittest.IsolatedAsyncioTestCase):
    def make_delivery(self, thread):
        pool = FakePool()
        namespace = {
            "asyncio": asyncio,
            "db_pool": pool,
            "completion_notification_lock": asyncio.Lock(),
            "COMPLETION_NOTIFICATION_MARKER": "\u2063grox-completion:{order_id}\u2063",
            "completed_message": lambda order: f"Completed order {order.order_id}",
            "retry_discord_request": lambda fn, message: fn(message),
        }
        function = load_function("deliver_completion_notification", namespace)
        return function, pool

    async def test_failed_discord_send_keeps_durable_pending_entry(self):
        thread = FakeThread(send_error=RuntimeError("discord unavailable"))
        deliver, pool = self.make_delivery(thread)

        result = await deliver(FakeOrder(), thread)

        self.assertFalse(result)
        self.assertIn("completion_notification_status", pool.connection.executed[0][0])
        self.assertIn("to_jsonb('pending'::text)", pool.connection.executed[0][0])
        self.assertEqual(len(pool.connection.executed), 1)
        self.assertEqual(thread.sent, [])

    async def test_cancelled_or_changed_order_is_not_reopened_for_notification(self):
        thread = FakeThread()
        deliver, pool = self.make_delivery(thread)
        pool.connection.no_update = True

        result = await deliver(FakeOrder(), thread)

        self.assertFalse(result)
        self.assertEqual(thread.sent, [])
        self.assertIn("AND status = 'COMPLETED'", pool.connection.executed[0][0])
        self.assertEqual(len(pool.connection.executed), 1)

    async def test_successful_send_marks_outbox_sent(self):
        thread = FakeThread()
        deliver, pool = self.make_delivery(thread)

        result = await deliver(FakeOrder(), thread)

        self.assertTrue(result)
        self.assertEqual(len(thread.sent), 1)
        self.assertIn("grox-completion:42", thread.sent[0])
        self.assertEqual(len(pool.connection.executed), 2)
        self.assertIn("'completion_notification_status', 'sent'", pool.connection.executed[1][0])

    async def test_existing_marker_prevents_duplicate_discord_send(self):
        marker = "\u2063grox-completion:42\u2063"
        thread = FakeThread(history=[FakeMessage(f"Completed order 42\\n{marker}")])
        deliver, pool = self.make_delivery(thread)

        result = await deliver(FakeOrder(), thread)

        self.assertTrue(result)
        self.assertEqual(thread.sent, [])
        self.assertEqual(len(pool.connection.executed), 2)

    async def test_retry_worker_selects_only_pending_completed_orders(self):
        thread = FakeThread()
        pool = FakePool([{
            "order_id": 42,
            "payload": {
                "order_id": 42, "discord_message_id": 12, "client_id": 13,
                "client_name": "owner", "thread_id": 99, "status": "COMPLETED",
            },
        }])
        bot = type("Bot", (), {"fetch_channel": lambda self, channel_id: asyncio.sleep(0, result=thread)})()
        delivered = []

        async def deliver(order, channel):
            delivered.append((order.order_id, channel))
            return True

        namespace = {
            "db_pool": pool,
            "discord_ready": True,
            "json": __import__("json"),
            "Order": FakeOrder,
            "bot": bot,
            "discord": type("Discord", (), {"Thread": FakeThread}),
            "deliver_completion_notification": deliver,
            "asyncio": asyncio,
        }
        retry = load_function("retry_pending_completion_notifications", namespace)

        pending = await retry()

        self.assertFalse(pending)
        self.assertIn("status = 'COMPLETED'", pool.connection.fetch_query)
        self.assertIn("completion_notification_status' = 'pending'", pool.connection.fetch_query)
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0][0], 42)

    def test_completed_order_does_not_emit_contradictory_generic_failure(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        process = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "process_order"
        )
        source = ast.get_source_segment(source_path.read_text(encoding="utf-8"), process)
        self.assertIn('if not ("order" in locals() and order.status == "COMPLETED"):', source)
        self.assertIn("deliver_completion_notification(order, thread)", source)


if __name__ == "__main__":
    unittest.main()
