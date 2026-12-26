import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
import unittest


class FakeHTTPException(Exception):
    def __init__(self, status, message="rate limit"):
        super().__init__(message)
        self.status = status
        self.response = SimpleNamespace(headers={"Retry-After": "0"})


def load_retry_function():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "retry_discord_request"
    )
    module = ast.Module(body=[function], type_ignores=[])
    namespace = {
        "asyncio": asyncio,
        "discord": SimpleNamespace(HTTPException=FakeHTTPException),
        "discord_retry_delay": lambda error, attempt: (0, "test retry"),
    }
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["retry_discord_request"]


def load_progress_notification_function():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "notify_order_progress"
    )
    module = ast.Module(body=[function], type_ignores=[])
    async def retry(request, *args, **kwargs):
        return await request(*args, **kwargs)
    namespace = {"asyncio": asyncio, "retry_discord_request": retry}
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["notify_order_progress"]


class DiscordSendRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_progress_notification_failure_does_not_abort_workflow(self):
        notify = load_progress_notification_function()

        class BrokenChannel:
            async def send(self, message):
                raise RuntimeError("Discord unavailable")

        await notify(BrokenChannel(), "progress")


    async def test_progress_notification_preserves_cancellation(self):
        notify = load_progress_notification_function()

        class CancelledChannel:
            async def send(self, message):
                raise asyncio.CancelledError()

        with self.assertRaises(asyncio.CancelledError):
            await notify(CancelledChannel(), "progress")


    async def test_retries_global_429_and_sends_once(self):
        retry = load_retry_function()
        calls = 0

        async def send():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise FakeHTTPException(429)
            return "sent"

        self.assertEqual(await retry(send), "sent")
        self.assertEqual(calls, 2)

    async def test_retries_cloudflare_1015(self):
        retry = load_retry_function()
        calls = 0

        async def send():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise FakeHTTPException(403, "Cloudflare 1015 rate limited")
            return "sent"

        self.assertEqual(await retry(send), "sent")
        self.assertEqual(calls, 2)

    async def test_does_not_retry_permission_errors(self):
        retry = load_retry_function()
        calls = 0

        async def send():
            nonlocal calls
            calls += 1
            raise FakeHTTPException(403, "Forbidden")

        with self.assertRaises(FakeHTTPException):
            await retry(send)
        self.assertEqual(calls, 1)

    async def test_stops_after_bounded_attempts(self):
        retry = load_retry_function()
        calls = 0

        async def send():
            nonlocal calls
            calls += 1
            raise FakeHTTPException(429)

        with self.assertRaises(FakeHTTPException):
            await retry(send)
        self.assertEqual(calls, 4)


    async def test_does_not_retry_generic_server_error(self):
        retry = load_retry_function()
        calls = 0

        async def send():
            nonlocal calls
            calls += 1
            raise FakeHTTPException(500, "server error")

        with self.assertRaises(FakeHTTPException):
            await retry(send)
        self.assertEqual(calls, 1)

    async def test_does_not_retry_transport_timeout(self):
        retry = load_retry_function()
        calls = 0

        async def send():
            nonlocal calls
            calls += 1
            raise TimeoutError("response lost after request submission")

        with self.assertRaises(TimeoutError):
            await retry(send)
        self.assertEqual(calls, 1)

    async def test_does_not_retry_cancelled_send(self):
        retry = load_retry_function()
        calls = 0

        async def send():
            nonlocal calls
            calls += 1
            raise asyncio.CancelledError()

        with self.assertRaises(asyncio.CancelledError):
            await retry(send)
        self.assertEqual(calls, 1)


    async def test_preserves_same_nonce_across_rate_limit_retry(self):
        retry = load_retry_function()
        calls = []
        stable_nonce = 123456

        async def send(**kwargs):
            calls.append(kwargs.get("nonce"))
            if len(calls) == 1:
                raise FakeHTTPException(429)
            return "sent"

        self.assertEqual(await retry(send, nonce=stable_nonce), "sent")
        self.assertEqual(calls, [stable_nonce, stable_nonce])


if __name__ == "__main__":
    unittest.main()
