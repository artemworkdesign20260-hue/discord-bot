import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
import unittest


class FakeHTTPException(Exception):
    def __init__(self, status, message="rate limit", retry_after="0"):
        super().__init__(message)
        self.status = status
        self.response = SimpleNamespace(headers={"Retry-After": retry_after})


class FakeClientError(Exception):
    pass


class FakeAsyncio:
    CancelledError = asyncio.CancelledError
    TimeoutError = asyncio.TimeoutError

    clock = None

    @staticmethod
    async def sleep(delay):
        if FakeAsyncio.clock is not None:
            FakeAsyncio.clock.now += delay


def load_retry_function(clock=None):
    clock = clock or SimpleNamespace(now=0.0)
    FakeAsyncio.clock = clock
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "retry_discord_request"
    )
    module = ast.Module(body=[function], type_ignores=[])
    def retry_delay(error, attempt):
        if "1015" in str(error):
            return 1800, "Cloudflare test"
        return int(float(error.response.headers["Retry-After"])), "test retry"

    namespace = {
        "asyncio": FakeAsyncio,
        "aiohttp": SimpleNamespace(ClientError=FakeClientError),
        "discord": SimpleNamespace(HTTPException=FakeHTTPException),
        "discord_retry_delay": retry_delay,
        "time": SimpleNamespace(monotonic=lambda: clock.now),
    }
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["retry_discord_request"]


def load_completion_sender():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "send_order_completion"
    )
    module = ast.Module(body=[function], type_ignores=[])
    calls = []

    async def retry(request, *args, **kwargs):
        calls.append((request, args, kwargs))
        return "sent"

    namespace = {
        "retry_discord_request": retry,
        "completed_message": lambda order: f"completed {order.order_id}",
    }
    exec(compile(ast.fix_missing_locations(module), str(source_path), "exec"), namespace)
    return namespace[function.name], calls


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
    async def test_process_order_uses_nonce_protected_completion_sender(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        process_order = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "process_order"
        )
        calls = [
            node for node in ast.walk(process_order)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "send_order_completion"
        ]
        self.assertEqual(len(calls), 1)

    async def test_recovery_verification_uses_nonce_protected_completion_sender(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        recovery = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "verify_recovered_render_orders"
        )
        calls = [
            node for node in ast.walk(recovery)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "send_order_completion"
        ]
        self.assertEqual(len(calls), 1)

    async def test_completion_sender_uses_stable_bounded_nonce(self):
        send, calls = load_completion_sender()
        send_callable = object()
        thread = SimpleNamespace(send=send_callable)
        order = SimpleNamespace(order_id=2001)

        self.assertEqual(await send(thread, order), "sent")
        self.assertEqual(len(calls), 1)
        request, args, kwargs = calls[0]
        self.assertIs(request, send_callable)
        self.assertEqual(args, ("completed 2001",))
        self.assertEqual(kwargs["nonce"], "g2001c")
        self.assertLessEqual(len(kwargs["nonce"]), 25)

    async def test_retry_reuses_same_nonce_for_each_attempt(self):
        retry = load_retry_function()
        attempts = []

        async def send(*args, **kwargs):
            attempts.append(kwargs["nonce"])
            if len(attempts) == 1:
                raise FakeHTTPException(429)
            return "sent"

        result = await retry(send, "completion", nonce="g2001c")

        self.assertEqual(result, "sent")
        self.assertEqual(attempts, ["g2001c", "g2001c"])


    async def test_retries_ambiguous_network_failure_with_same_nonce(self):
        retry = load_retry_function()
        attempts = []

        async def send(*args, **kwargs):
            attempts.append(kwargs["nonce"])
            if len(attempts) == 1:
                raise FakeClientError("connection reset after request")
            return "sent"

        result = await retry(send, "completion", nonce="g2001c")

        self.assertEqual(result, "sent")
        self.assertEqual(attempts, ["g2001c", "g2001c"])

    async def test_retries_timeout_with_same_nonce(self):
        retry = load_retry_function()
        attempts = []

        async def send(*args, **kwargs):
            attempts.append(kwargs["nonce"])
            if len(attempts) == 1:
                raise asyncio.TimeoutError("response timed out")
            return "sent"

        result = await retry(send, "completion", nonce="g2001c")

        self.assertEqual(result, "sent")
        self.assertEqual(attempts, ["g2001c", "g2001c"])

    async def test_request_latency_counts_toward_nonce_retry_window(self):
        clock = SimpleNamespace(now=0.0)
        retry = load_retry_function(clock)
        attempts = 0

        async def send(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                # The request itself consumes almost the entire safe window.
                clock.now += 59
                raise FakeClientError("response lost after server accepted")
            return "sent"

        with self.assertRaises(FakeClientError):
            await retry(send, "completion", nonce="g2001c")

        self.assertEqual(attempts, 1)
        self.assertEqual(clock.now, 59)

    async def test_does_not_retry_timeout_without_nonce(self):
        retry = load_retry_function()
        attempts = 0

        async def send():
            nonlocal attempts
            attempts += 1
            raise asyncio.TimeoutError("response timed out")

        with self.assertRaises(asyncio.TimeoutError):
            await retry(send)

        self.assertEqual(attempts, 1)

    async def test_preserves_cancellation_during_send_retry(self):
        retry = load_retry_function()
        attempts = 0

        async def send(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            raise asyncio.CancelledError()

        with self.assertRaises(asyncio.CancelledError):
            await retry(send, "completion", nonce="g2001c")

        self.assertEqual(attempts, 1)


    async def test_retries_server_error_only_for_nonce_protected_send(self):
        retry = load_retry_function()
        attempts = []

        async def send(*args, **kwargs):
            attempts.append(kwargs.get("nonce"))
            if len(attempts) == 1:
                raise FakeHTTPException(502, "bad gateway")
            return "sent"

        result = await retry(send, "completion", nonce="g2001c")

        self.assertEqual(result, "sent")
        self.assertEqual(attempts, ["g2001c", "g2001c"])

    async def test_does_not_reuse_nonce_after_long_rate_limit_delay(self):
        retry = load_retry_function()
        attempts = 0

        async def send(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            raise FakeHTTPException(429, retry_after="300")

        with self.assertRaises(FakeHTTPException):
            await retry(send, "completion", nonce="g2001c")

        self.assertEqual(attempts, 1)

    async def test_total_nonce_retry_sleep_stays_within_one_minute(self):
        retry = load_retry_function()
        attempts = 0

        async def send(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            raise FakeHTTPException(429, retry_after="40")

        with self.assertRaises(FakeHTTPException):
            await retry(send, "completion", nonce="g2001c")

        self.assertEqual(attempts, 2)


    async def test_does_not_retry_ambiguous_network_failure_without_nonce(self):
        retry = load_retry_function()
        attempts = 0

        async def send():
            nonlocal attempts
            attempts += 1
            raise FakeClientError("connection reset")

        with self.assertRaises(FakeClientError):
            await retry(send)

        self.assertEqual(attempts, 1)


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


if __name__ == "__main__":
    unittest.main()
