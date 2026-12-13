import ast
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


if __name__ == "__main__":
    unittest.main()
