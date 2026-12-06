"""Behavioral tests for Grox health/readiness and Discord reconnect policy."""
import ast
from pathlib import Path
import re
import unittest


MAIN_PATH = Path(__file__).resolve().parents[1] / "main.py"


class FakeBot:
    @staticmethod
    def event(function):
        return function


class FakeWeb:
    @staticmethod
    def json_response(payload, status=200):
        return {"payload": payload, "status": status}


def load_functions(*names):
    source = MAIN_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(MAIN_PATH))
    selected = [
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in names
    ]
    found = {node.name for node in selected}
    if found != set(names):
        raise AssertionError("Missing functions: " + ", ".join(sorted(set(names) - found)))
    namespace = {"web": FakeWeb, "re": re, "bot": FakeBot(), "discord_ready": False}
    exec(
        compile(ast.Module(body=selected, type_ignores=[]), "<grox-health-tests>", "exec"),
        namespace,
    )
    return namespace


class HealthEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_liveness_stays_healthy_while_discord_is_not_ready(self):
        namespace = load_functions("health_handler")
        namespace["discord_ready"] = False

        response = await namespace["health_handler"](None)

        self.assertEqual(response["status"], 200)
        self.assertEqual(response["payload"]["status"], "ok")
        self.assertFalse(response["payload"]["discord_ready"])

    async def test_readiness_returns_503_until_discord_gateway_is_ready(self):
        namespace = load_functions("readiness_handler")
        namespace["discord_ready"] = False

        response = await namespace["readiness_handler"](None)

        self.assertEqual(response["status"], 503)
        self.assertEqual(response["payload"], {
            "status": "starting",
            "discord_ready": False,
        })

    async def test_readiness_returns_200_after_discord_gateway_is_ready(self):
        namespace = load_functions("readiness_handler")
        namespace["discord_ready"] = True

        response = await namespace["readiness_handler"](None)

        self.assertEqual(response["status"], 200)
        self.assertEqual(response["payload"], {
            "status": "ok",
            "discord_ready": True,
        })


class GatewayStateTransitionTests(unittest.IsolatedAsyncioTestCase):
    async def test_disconnect_clears_gateway_readiness(self):
        namespace = load_functions("on_disconnect")
        namespace["discord_ready"] = True

        await namespace["on_disconnect"]()

        self.assertFalse(namespace["discord_ready"])

    async def test_resume_restores_gateway_readiness(self):
        namespace = load_functions("on_resumed")
        namespace["discord_ready"] = False

        await namespace["on_resumed"]()

        self.assertTrue(namespace["discord_ready"])


class DiscordReconnectPolicyTests(unittest.TestCase):
    def setUp(self):
        self.retry_delay = load_functions("discord_retry_delay")["discord_retry_delay"]

    def test_rate_limit_uses_retry_after_header_when_larger(self):
        error = type("HttpError", (), {
            "status": 429,
            "response": type("Response", (), {
                "headers": {"Retry-After": "180"},
            })(),
        })()

        delay, reason = self.retry_delay(error, 1)

        self.assertEqual(delay, 180)
        self.assertIn("429", reason)

    def test_cloudflare_1015_uses_long_backoff(self):
        error = RuntimeError("Cloudflare error 1015: rate limited")

        delay, reason = self.retry_delay(error, 1)

        self.assertEqual(delay, 1800)
        self.assertIn("1015", reason)

    def test_authentication_failure_uses_one_hour_backoff(self):
        error = type("HttpError", (), {
            "status": 401,
            "response": type("Response", (), {"headers": {}})(),
        })()

        delay, reason = self.retry_delay(error, 1)

        self.assertEqual(delay, 3600)
        self.assertIn("авторизацію", reason)

    def test_transient_http_error_uses_bounded_exponential_backoff(self):
        error = type("HttpError", (), {
            "status": 500,
            "response": type("Response", (), {"headers": {}})(),
        })()

        first_delay, _ = self.retry_delay(error, 1)
        fourth_delay, _ = self.retry_delay(error, 4)
        late_delay, _ = self.retry_delay(error, 20)

        self.assertEqual(first_delay, 15)
        self.assertEqual(fourth_delay, 120)
        self.assertEqual(late_delay, 240)


if __name__ == "__main__":
    unittest.main()
