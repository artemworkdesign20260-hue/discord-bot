import ast
import asyncio
import math
from pathlib import Path
from types import SimpleNamespace
import unittest


class FakeHTTPException(Exception):
    def __init__(self, status, message="rate limit", retry_after="0"):
        super().__init__(message)
        self.status = status
        self.response = SimpleNamespace(headers={"Retry-After": retry_after})


def load_retry_function(waited_delays=None):
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "retry_discord_request"
    )
    module = ast.Module(body=[function], type_ignores=[])
    if waited_delays is None:
        waited_delays = []

    async def wait_for_retry_delay(delay):
        waited_delays.append(delay)

    namespace = {
        "asyncio": asyncio,
        "discord": SimpleNamespace(HTTPException=FakeHTTPException),
        "discord_retry_delay": lambda error, attempt: (61, "test retry"),
        "wait_for_retry_delay": wait_for_retry_delay,
    }
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["retry_discord_request"]


def load_retry_delay_function():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "discord_retry_delay"
    )
    module = ast.Module(body=[function], type_ignores=[])
    namespace = {"math": __import__("math"), "Decimal": __import__("decimal").Decimal, "InvalidOperation": __import__("decimal").InvalidOperation, "ROUND_CEILING": __import__("decimal").ROUND_CEILING}
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["discord_retry_delay"]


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


    def test_retry_after_rejects_non_finite_values(self):
        delay = load_retry_delay_function()
        for value in ("inf", "-inf", "nan", "not-a-number"):
            with self.subTest(retry_after=value):
                seconds, _ = delay(FakeHTTPException(429, retry_after=value), 1)
                self.assertEqual(seconds, 60)

    def test_retry_after_preserves_large_finite_values(self):
        delay = load_retry_delay_function()
        seconds, _ = delay(FakeHTTPException(429, retry_after="999999999999999999999"), 1)
        self.assertEqual(seconds, 10**21)

    def test_retry_after_preserves_very_large_finite_values(self):
        delay = load_retry_delay_function()
        seconds, _ = delay(FakeHTTPException(429, retry_after="1e308"), 1)
        self.assertEqual(seconds, math.ceil(1e308))

    def test_retry_after_preserves_values_beyond_float_range(self):
        delay = load_retry_delay_function()
        seconds, _ = delay(FakeHTTPException(429, retry_after="1e400"), 1)
        self.assertEqual(seconds, 10**400)

    def test_retry_after_preserves_exponent_values_beyond_float_range(self):
        delay = load_retry_delay_function()
        seconds, _ = delay(FakeHTTPException(429, retry_after="1e309"), 1)
        self.assertEqual(seconds, 10**309)

    def test_retry_after_preserves_extreme_decimal_exponent_without_integer_expansion(self):
        delay = load_retry_delay_function()
        seconds, _ = delay(FakeHTTPException(429, retry_after="1e1000000"), 1)
        self.assertEqual(str(seconds), "1E+1000000")

    def test_retry_after_rounds_fractional_seconds_up(self):
        delay = load_retry_delay_function()
        seconds, _ = delay(FakeHTTPException(429, retry_after="61.2"), 1)
        self.assertEqual(seconds, 62)

    def test_retry_after_negative_value_uses_backoff(self):
        delay = load_retry_delay_function()
        seconds, _ = delay(FakeHTTPException(429, retry_after="-5"), 1)
        self.assertEqual(seconds, 60)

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

    async def test_retry_uses_shutdown_aware_delay_helper(self):
        waited_delays = []
        retry = load_retry_function(waited_delays)
        calls = 0

        async def send():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise FakeHTTPException(429)
            return "sent"

        self.assertEqual(await retry(send), "sent")
        self.assertEqual(calls, 2)
        self.assertEqual(waited_delays, [61])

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
