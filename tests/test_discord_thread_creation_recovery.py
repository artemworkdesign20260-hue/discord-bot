import ast
import asyncio
from pathlib import Path
import unittest


class FakeThread:
    def __init__(self, thread_id, parent_id):
        self.id = thread_id
        self.parent_id = parent_id


class FakeHTTPException(Exception):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.status = status


class FakeDiscord:
    Thread = FakeThread
    HTTPException = FakeHTTPException

    class NotFound(Exception):
        pass

    class Forbidden(Exception):
        pass


class FakeAiohttp:
    class ClientError(Exception):
        pass


class FakeChannel:
    def __init__(self, channel_id, thread):
        self.id = channel_id
        self.thread = thread
        self.fetch_calls = 0

    async def fetch_message(self, message_id):
        self.fetch_calls += 1
        return type("FetchedMessage", (), {"thread": self.thread})()


class FakeMessage:
    def __init__(self, *, message_id=7001, channel_id=8001, thread=None,
                 create_error=None, create_result=None):
        self.id = message_id
        self.channel = FakeChannel(channel_id, thread)
        self.create_error = create_error
        self.create_result = create_result
        self.create_calls = 0

    async def create_thread(self, **kwargs):
        self.create_calls += 1
        if self.create_error:
            raise self.create_error
        return self.create_result


def load_thread_functions():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    names = {
        "ThreadCreationUncertainError",
        "reconcile_created_order_thread",
        "create_order_thread_with_retry",
    }
    nodes = [
        node for node in tree.body
        if (
            isinstance(node, ast.ClassDef) and node.name in names
        ) or (
            isinstance(node, ast.AsyncFunctionDef) and node.name in names
        )
    ]
    module = ast.Module(
        body=[
            ast.ImportFrom(
                module="__future__",
                names=[ast.alias(name="annotations")],
                level=0,
            ),
            *nodes,
        ],
        type_ignores=[],
    )
    namespace = {
        "asyncio": asyncio,
        "aiohttp": FakeAiohttp,
        "discord": FakeDiscord,
        "discord_retry_delay": lambda error, attempt: (0, "test rate limit"),
    }
    exec(compile(ast.fix_missing_locations(module), str(source_path), "exec"), namespace)
    return namespace


class DiscordThreadCreationRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_recovers_existing_thread_without_second_create(self):
        namespace = load_thread_functions()
        thread = FakeThread(7001, 8001)
        message = FakeMessage(thread=thread, create_error=asyncio.TimeoutError())
        order = type("Order", (), {"order_id": 123})()

        result = await namespace["create_order_thread_with_retry"](message, order)

        self.assertIs(result, thread)
        self.assertEqual(message.create_calls, 1)
        self.assertEqual(message.channel.fetch_calls, 1)

    async def test_ambiguous_timeout_without_visible_thread_fails_closed(self):
        namespace = load_thread_functions()
        message = FakeMessage(thread=None, create_error=asyncio.TimeoutError())
        order = type("Order", (), {"order_id": 123})()

        with self.assertRaises(namespace["ThreadCreationUncertainError"]):
            await namespace["create_order_thread_with_retry"](message, order)

        self.assertEqual(message.create_calls, 1)
        self.assertEqual(message.channel.fetch_calls, 1)

    async def test_server_error_recovers_thread_without_second_create(self):
        namespace = load_thread_functions()
        thread = FakeThread(7001, 8001)
        message = FakeMessage(thread=thread, create_error=FakeHTTPException(500))
        order = type("Order", (), {"order_id": 123})()

        result = await namespace["create_order_thread_with_retry"](message, order)

        self.assertIs(result, thread)
        self.assertEqual(message.create_calls, 1)
        self.assertEqual(message.channel.fetch_calls, 1)

    async def test_rate_limit_retries_before_creating_thread(self):
        namespace = load_thread_functions()
        thread = FakeThread(7001, 8001)

        class RateLimitedThenCreated(FakeMessage):
            async def create_thread(self, **kwargs):
                self.create_calls += 1
                if self.create_calls == 1:
                    raise FakeHTTPException(429)
                return thread

        message = RateLimitedThenCreated(thread=None)
        order = type("Order", (), {"order_id": 123})()

        result = await namespace["create_order_thread_with_retry"](message, order)

        self.assertIs(result, thread)
        self.assertEqual(message.create_calls, 2)
        self.assertEqual(message.channel.fetch_calls, 0)

    async def test_wrong_parent_thread_is_rejected(self):
        namespace = load_thread_functions()
        message = FakeMessage(
            thread=FakeThread(7001, 9999),
            create_error=asyncio.TimeoutError(),
        )
        order = type("Order", (), {"order_id": 123})()

        with self.assertRaises(namespace["ThreadCreationUncertainError"]):
            await namespace["create_order_thread_with_retry"](message, order)

        self.assertEqual(message.create_calls, 1)


if __name__ == "__main__":
    unittest.main()
