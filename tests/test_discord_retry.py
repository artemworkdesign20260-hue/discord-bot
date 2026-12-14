import ast
import asyncio
import pathlib
import unittest

from groq_retry import parse_retry_delay_seconds


ROOT = pathlib.Path(__file__).resolve().parents[1]
MAIN_SOURCE = ROOT / "main.py"


def load_discord_retry_delay():
    tree = ast.parse(MAIN_SOURCE.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "discord_retry_delay"
    )
    module = ast.Module(body=[function], type_ignores=[])
    namespace = {"parse_retry_delay_seconds": parse_retry_delay_seconds}
    exec(compile(module, str(MAIN_SOURCE), "exec"), namespace)
    return namespace["discord_retry_delay"]


class FakeResponse:
    def __init__(self, headers=None):
        self.headers = headers or {}


class FakeHTTPError(Exception):
    def __init__(self, status, headers=None, message="Discord HTTP error"):
        super().__init__(message)
        self.status = status
        self.response = FakeResponse(headers)


class DiscordRetryDelayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.retry_delay = staticmethod(load_discord_retry_delay())

    def test_429_honors_fractional_retry_after_header(self):
        error = FakeHTTPError(429, {"Retry-After": "0.5"})
        self.assertEqual(self.retry_delay(error, 1)[0], 1)

    def test_429_honors_server_retry_after_instead_of_default_backoff(self):
        error = FakeHTTPError(429, {"Retry-After": "12"})
        self.assertEqual(self.retry_delay(error, 1)[0], 12)

    def test_429_uses_exponential_fallback_without_header(self):
        error = FakeHTTPError(429)
        self.assertEqual(self.retry_delay(error, 1)[0], 60)
        self.assertEqual(self.retry_delay(error, 2)[0], 120)
        self.assertEqual(self.retry_delay(error, 3)[0], 240)

    def test_cloudflare_1015_keeps_long_cooldown(self):
        error = FakeHTTPError(429, {"Retry-After": "30"}, "Cloudflare 1015 rate limited")
        self.assertEqual(self.retry_delay(error, 1)[0], 1800)

    def test_authentication_errors_keep_long_cooldown(self):
        error = FakeHTTPError(403, {"Retry-After": "4000"})
        self.assertEqual(self.retry_delay(error, 1)[0], 4000)

    def test_cloudflare_1015_without_retry_after_uses_long_cooldown(self):
        error = FakeHTTPError(429, message="Cloudflare 1015 rate limited")
        self.assertEqual(self.retry_delay(error, 1)[0], 1800)

    def test_authentication_error_without_retry_after_uses_long_cooldown(self):
        error = FakeHTTPError(403)
        self.assertEqual(self.retry_delay(error, 1)[0], 3600)

    def test_other_http_error_without_retry_after_uses_bounded_backoff(self):
        error = FakeHTTPError(500)
        self.assertEqual(self.retry_delay(error, 1)[0], 15)



class FakeThread:
    id = 987654321


class FakeMessage:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    async def create_thread(self, **kwargs):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class FakeNetworkError(Exception):
    pass


def load_create_order_thread_with_retry(sleep_calls):
    tree = ast.parse(MAIN_SOURCE.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "create_order_thread_with_retry"
    )
    error_class = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef)
        and node.name == "ThreadCreationUncertainError"
    )
    function.returns = None
    for arg in function.args.args + function.args.kwonlyargs:
        arg.annotation = None
    for arg in (function.args.vararg, function.args.kwarg):
        if arg is not None:
            arg.annotation = None
    namespace = {
        "discord": __import__("types").SimpleNamespace(HTTPException=FakeHTTPError),
        "asyncio": __import__("types").SimpleNamespace(
            sleep=fake_sleep_factory(sleep_calls),
            TimeoutError=asyncio.TimeoutError,
        ),
        "aiohttp": __import__("types").SimpleNamespace(ClientError=FakeNetworkError),
        "discord_retry_delay": load_discord_retry_delay(),
        "print": lambda *args, **kwargs: None,
    }
    module = ast.Module(body=[error_class, function], type_ignores=[])
    exec(compile(module, str(MAIN_SOURCE), "exec"), namespace)
    return namespace["create_order_thread_with_retry"], namespace["ThreadCreationUncertainError"]


def fake_sleep_factory(sleep_calls):
    async def fake_sleep(delay):
        sleep_calls.append(delay)
    return fake_sleep


class DiscordThreadRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_429_retries_then_returns_created_thread(self):
        sleep_calls = []
        retry, _uncertain = load_create_order_thread_with_retry(sleep_calls)
        thread = FakeThread()
        message = FakeMessage([
            FakeHTTPError(429, {"Retry-After": "0.5"}),
            thread,
        ])
        order = __import__("types").SimpleNamespace(order_id=42)

        result = await retry(message, order)

        self.assertIs(result, thread)
        self.assertEqual(message.calls, 2)
        self.assertEqual(sleep_calls, [1])

    async def test_non_429_http_error_is_not_retried(self):
        sleep_calls = []
        retry, _uncertain = load_create_order_thread_with_retry(sleep_calls)
        message = FakeMessage([FakeHTTPError(403)])
        order = __import__("types").SimpleNamespace(order_id=43)

        with self.assertRaises(FakeHTTPError):
            await retry(message, order)

        self.assertEqual(message.calls, 1)
        self.assertEqual(sleep_calls, [])

    async def test_repeated_429_responses_stop_after_eight_rejected_attempts(self):
        sleep_calls = []
        retry, _uncertain = load_create_order_thread_with_retry(sleep_calls)
        message = FakeMessage([FakeHTTPError(429) for _ in range(8)])
        order = __import__("types").SimpleNamespace(order_id=47)

        with self.assertRaises(FakeHTTPError):
            await retry(message, order)

        self.assertEqual(message.calls, 8)
        self.assertEqual(len(sleep_calls), 7)


    async def test_5xx_response_is_uncertain_and_not_retried(self):
        sleep_calls = []
        retry, uncertain = load_create_order_thread_with_retry(sleep_calls)
        message = FakeMessage([FakeHTTPError(500)])

        with self.assertRaises(uncertain):
            await retry(message, __import__("types").SimpleNamespace(order_id=44))

        self.assertEqual(message.calls, 1)
        self.assertEqual(sleep_calls, [])

    async def test_timeout_is_uncertain_and_not_retried(self):
        sleep_calls = []
        retry, uncertain = load_create_order_thread_with_retry(sleep_calls)
        message = FakeMessage([asyncio.TimeoutError()])

        with self.assertRaises(uncertain):
            await retry(message, __import__("types").SimpleNamespace(order_id=45))

        self.assertEqual(message.calls, 1)
        self.assertEqual(sleep_calls, [])

    async def test_network_error_is_uncertain_and_not_retried(self):
        sleep_calls = []
        retry, uncertain = load_create_order_thread_with_retry(sleep_calls)
        message = FakeMessage([FakeNetworkError("connection lost")])

        with self.assertRaises(uncertain):
            await retry(message, __import__("types").SimpleNamespace(order_id=46))

        self.assertEqual(message.calls, 1)
        self.assertEqual(sleep_calls, [])



if __name__ == "__main__":
    unittest.main()
