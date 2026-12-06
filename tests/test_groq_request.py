"""Behavioral tests for Grox's Groq HTTP retry and response handling."""
import ast
import asyncio
import json
import random
import re
import unittest
from pathlib import Path


MAIN_PATH = Path(__file__).resolve().parents[1] / "main.py"


class FakeClientError(Exception):
    pass


class FakeResponse:
    def __init__(self, status, payload=None, headers=None, raw_text=None):
        self.status = status
        self.headers = headers or {}
        self._payload = payload
        self._raw_text = raw_text

    async def text(self):
        if self._raw_text is not None:
            return self._raw_text
        return json.dumps(self._payload)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeRequest:
    def __init__(self, response):
        self.response = response

    async def __aenter__(self):
        if isinstance(self.response, BaseException):
            raise self.response
        return self.response

    async def __aexit__(self, *args):
        return False


class FakeSession:
    responses = []
    requests = []

    def __init__(self, timeout=None):
        self.timeout = timeout

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def post(self, url, headers=None, json=None):
        self.requests.append({
            "url": url,
            "headers": headers,
            "payload": dict(json or {}),
        })
        if not self.responses:
            raise AssertionError("Unexpected extra Groq HTTP request")
        return FakeRequest(self.responses.pop(0))


class FakeAiohttp:
    ClientError = FakeClientError
    ClientSession = FakeSession

    @staticmethod
    def ClientTimeout(total=None):
        return {"total": total}


def _load_groq_function():
    source = MAIN_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(MAIN_PATH))
    node = next(
        item for item in tree.body
        if isinstance(item, ast.AsyncFunctionDef)
        and item.name == "_groq_request_unlocked"
    )
    namespace = {
        "asyncio": asyncio,
        "aiohttp": FakeAiohttp,
        "json": json,
        "re": re,
        "random": random,
        "GROQ_RETRIES": 2,
        "GROQ_TPM_LIMIT": 8000,
        "GROQ_TPM_RESERVE": 700,
        "GROQ_MIN_COMPLETION_TOKENS": 256,
        "GROQ_MODEL": "test/model",
        "GROQ_API_KEY": "test-key-not-real",
        "CLIENT_TIMEOUT": 30,
        "estimate_groq_prompt_tokens": lambda prompt: 10,
        "safe_error_detail": lambda error: type(error).__name__ + ": " + str(error),
        "redact_sensitive_text": lambda value: str(value),
    }
    module = ast.Module(body=[node], type_ignores=[])
    exec(compile(module, "<groq-request-under-test>", "exec"), namespace)
    return namespace["_groq_request_unlocked"]


def _success(content="answer", finish_reason="stop"):
    return FakeResponse(200, {
        "choices": [{
            "message": {"content": content},
            "finish_reason": finish_reason,
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
    })


class GroqRequestBehaviorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeSession.responses = []
        FakeSession.requests = []
        self.function = _load_groq_function()
        self.delays = []

        async def fake_sleep(delay):
            self.delays.append(delay)

        self.namespace = {
            "asyncio": asyncio,
            "aiohttp": FakeAiohttp,
        }
        self.original_sleep = asyncio.sleep
        self.original_uniform = random.uniform
        asyncio.sleep = fake_sleep
        random.uniform = lambda low, high: 0.1

    def tearDown(self):
        asyncio.sleep = self.original_sleep
        random.uniform = self.original_uniform

    async def test_429_honors_numeric_retry_after_header(self):
        FakeSession.responses = [
            FakeResponse(
                429,
                {"error": {"message": "rate limit"}},
                headers={"Retry-After": "7"},
            ),
            _success(),
        ]
        result = await self.function("small prompt", 1000)
        self.assertEqual(result, "answer")
        self.assertEqual(len(FakeSession.requests), 2)
        self.assertGreaterEqual(self.delays[0], 7)
        self.assertLessEqual(self.delays[0], 120)

    async def test_413_reduces_output_budget_before_retry(self):
        FakeSession.responses = [
            FakeResponse(413, {"error": {"message": "request too large"}}),
            _success(),
        ]
        result = await self.function("small prompt", 30000)
        self.assertEqual(result, "answer")
        budgets = [item["payload"]["max_completion_tokens"] for item in FakeSession.requests]
        self.assertEqual(len(budgets), 2)
        self.assertLess(budgets[1], budgets[0])
        self.assertGreaterEqual(budgets[1], 256)

    async def test_413_at_minimum_budget_stops_after_one_retry(self):
        FakeSession.responses = [
            FakeResponse(413, {"error": {"message": "request too large"}}),
            FakeResponse(413, {"error": {"message": "request too large"}}),
        ]
        with self.assertRaisesRegex(RuntimeError, "HTTP 413"):
            await self.function("small prompt", 300)
        self.assertEqual(len(FakeSession.requests), 2)

    async def test_server_500_retries_then_succeeds(self):
        FakeSession.responses = [
            FakeResponse(500, {"error": {"message": "internal server error"}}),
            _success(),
        ]
        self.assertEqual(await self.function("small prompt", 1000), "answer")
        self.assertEqual(len(FakeSession.requests), 2)
        self.assertEqual(len(self.delays), 1)

    async def test_permanent_400_does_not_retry(self):
        FakeSession.responses = [
            FakeResponse(400, {"error": {"message": "invalid request"}}),
            _success(),
        ]
        with self.assertRaisesRegex(RuntimeError, "HTTP 400"):
            await self.function("small prompt", 1000)
        self.assertEqual(len(FakeSession.requests), 1)
        self.assertEqual(self.delays, [])

    async def test_malformed_success_payload_is_rejected(self):
        FakeSession.responses = [
            FakeResponse(200, {"unexpected": "shape"}),
            _success(),
        ]
        with self.assertRaisesRegex(RuntimeError, "choices"):
            await self.function("small prompt", 1000)
        self.assertEqual(len(FakeSession.requests), 1)

    async def test_truncated_response_is_rejected_without_metadata(self):
        FakeSession.responses = [_success(content="partial", finish_reason="length")]
        with self.assertRaisesRegex(RuntimeError, "обрізав відповідь"):
            await self.function("small prompt", 1000)
        self.assertEqual(len(FakeSession.requests), 1)

    async def test_truncated_response_is_reported_with_metadata(self):
        FakeSession.responses = [_success(content="partial", finish_reason="length")]
        result = await self.function("small prompt", 1000, return_metadata=True)
        self.assertEqual(result["content"], "partial")
        self.assertEqual(result["finish_reason"], "length")

    async def test_empty_prompt_is_rejected_before_http_request(self):
        with self.assertRaisesRegex(ValueError, "Порожній запит"):
            await self.function("   ", 1000)
        self.assertEqual(FakeSession.requests, [])


if __name__ == "__main__":
    unittest.main()
