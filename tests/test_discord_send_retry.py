import ast
import asyncio
import math
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
import unittest


class FakeHTTPException(Exception):
    def __init__(self, status, message="rate limit", retry_after="0"):
        super().__init__(message)
        self.status = status
        self.response = SimpleNamespace(headers={"Retry-After": retry_after})


def load_retry_function():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "retry_discord_request"
    )
    module = ast.Module(body=[function], type_ignores=[])
    async def sleep_in_chunks(delay):
        return None

    class DiscordRetryAfterUnrepresentable(asyncio.CancelledError):
        pass

    namespace = {
        "asyncio": asyncio,
        "discord": SimpleNamespace(HTTPException=FakeHTTPException),
        "discord_retry_delay": load_retry_delay_function(),
        "sleep_in_chunks": sleep_in_chunks,
        "DiscordRetryAfterUnrepresentable": DiscordRetryAfterUnrepresentable,
    }
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["retry_discord_request"]


def load_thread_retry_function():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "create_order_thread_with_retry"
    )
    module = ast.Module(body=[function], type_ignores=[])

    class RetryAfterUnrepresentable(RuntimeError):
        pass

    async def sleep_in_chunks(delay):
        return None

    def reject_unrepresentable(error, attempt):
        raise ValueError("refusing an early retry")

    namespace = {
        "discord": SimpleNamespace(
            HTTPException=FakeHTTPException,
            Message=object,
        ),
        "Order": object,
        "discord_retry_delay": reject_unrepresentable,
        "sleep_in_chunks": sleep_in_chunks,
        "DiscordThreadRateLimitRetryUnrepresentable": RetryAfterUnrepresentable,
    }
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["create_order_thread_with_retry"], RetryAfterUnrepresentable


def load_retry_delay_function():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "discord_retry_delay"
    )
    module = ast.Module(body=[function], type_ignores=[])
    namespace = {"math": __import__("math"), "Decimal": Decimal, "InvalidOperation": __import__("decimal").InvalidOperation}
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
    class DiscordRetryAfterUnrepresentable(asyncio.CancelledError):
        pass

    namespace = {
        "asyncio": asyncio,
        "retry_discord_request": retry,
        "DiscordRetryAfterUnrepresentable": DiscordRetryAfterUnrepresentable,
    }
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["notify_order_progress"]


class DiscordSendRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_progress_notification_failure_does_not_abort_workflow(self):
        notify = load_progress_notification_function()

        class BrokenChannel:
            async def send(self, message):
                raise RuntimeError("Discord unavailable")

        await notify(BrokenChannel(), "progress")


    async def test_progress_notification_skips_unrepresentable_rate_limit_without_aborting(self):
        notify = load_progress_notification_function()
        deadline_error = notify.__globals__["DiscordRetryAfterUnrepresentable"](
            "no safe deadline"
        )

        async def retry(request, *args, **kwargs):
            raise deadline_error

        class Channel:
            async def send(self, message):
                raise AssertionError("progress notification must not send directly")

        # Replace the extracted function's global retry helper with the same
        # exception class used by production.
        notify.__globals__["retry_discord_request"] = retry
        await notify(Channel(), "progress")


    async def test_progress_notification_preserves_cancellation(self):
        notify = load_progress_notification_function()

        class CancelledChannel:
            async def send(self, message):
                raise asyncio.CancelledError()

        with self.assertRaises(asyncio.CancelledError):
            await notify(CancelledChannel(), "progress")


    def test_retry_after_rejects_non_finite_values(self):
        delay = load_retry_delay_function()
        for value in ("inf", "-inf", "nan", "Infinity", "not-a-number"):
            with self.subTest(retry_after=value):
                seconds, _ = delay(FakeHTTPException(429, retry_after=value), 1)
                self.assertEqual(seconds, 60)

    def test_retry_after_preserves_large_finite_values_exactly(self):
        delay = load_retry_delay_function()
        for value in ("5000.25", "9007199254740993", "999999999999999999999", "1e309"):
            with self.subTest(retry_after=value):
                seconds, _ = delay(FakeHTTPException(429, retry_after=value), 1)
                self.assertEqual(seconds, math.ceil(Decimal(value)))

    def test_pathological_retry_after_fails_closed_instead_of_retrying_early(self):
        delay = load_retry_delay_function()
        with self.assertRaisesRegex(ValueError, "refusing an early retry"):
            delay(FakeHTTPException(429, retry_after="1e1001"), 1)

    def test_cloudflare_retry_after_is_never_shortened(self):
        delay = load_retry_delay_function()
        seconds, _ = delay(
            FakeHTTPException(403, "Cloudflare 1015 rate limited", retry_after="7200"),
            1,
        )
        self.assertEqual(seconds, 7200)

    def test_retry_after_rounds_fractional_seconds_up(self):
        delay = load_retry_delay_function()
        seconds, _ = delay(FakeHTTPException(429, retry_after="61.2"), 1)
        self.assertEqual(seconds, 62)

    def test_retry_after_negative_value_uses_backoff(self):
        delay = load_retry_delay_function()
        for value in ("-5", "-1e1001", "-1e100000000"):
            with self.subTest(retry_after=value):
                seconds, _ = delay(FakeHTTPException(429, retry_after=value), 1)
                self.assertEqual(seconds, 60)

    async def test_thread_retry_after_parse_failure_is_marked_definitive_no_effect(self):
        retry, expected_error = load_thread_retry_function()

        class Message:
            async def create_thread(self, **kwargs):
                raise FakeHTTPException(429)

        with self.assertRaises(expected_error) as raised:
            await retry(Message(), SimpleNamespace(order_id=3001))

        self.assertIsInstance(raised.exception.__cause__, ValueError)


    async def test_unrepresentable_retry_after_never_causes_an_early_retry(self):
        retry = load_retry_function()
        calls = 0

        async def send():
            nonlocal calls
            calls += 1
            raise FakeHTTPException(429, retry_after="1e1001")

        with self.assertRaises(asyncio.CancelledError) as raised:
            await retry(send)

        self.assertEqual(type(raised.exception).__name__, "DiscordRetryAfterUnrepresentable")
        self.assertEqual(calls, 1)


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

    def test_order_workers_keep_unrepresentable_retry_deadlines_resumable(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        expected_workers = {
            "process_order",
            "resume_interrupted_intake",
            "resume_interrupted_deployment",
        }
        functions = {
            node.name: node
            for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name in expected_workers
        }
        self.assertEqual(set(functions), expected_workers)

        for name, function in functions.items():
            with self.subTest(worker=name):
                handler = next(
                    (
                        node for node in ast.walk(function)
                        if isinstance(node, ast.ExceptHandler)
                        and isinstance(node.type, ast.Name)
                        and node.type.id == "DiscordRetryAfterUnrepresentable"
                    ),
                    None,
                )
                self.assertIsNotNone(handler)
                string_constants = {
                    node.value for node in ast.walk(handler)
                    if isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                }
                self.assertIn("INTERRUPTED", string_constants)
                self.assertIn("discord_retry_after_unrepresentable", string_constants)


if __name__ == "__main__":
    unittest.main()
