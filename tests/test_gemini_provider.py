import unittest
from types import SimpleNamespace

from gemini_provider import generate_gemini_text


class FakeModels:
    def __init__(self, response):
        self.response = response

    async def generate_content(self, **kwargs):
        return self.response


class FakeClient:
    def __init__(self, response):
        self.aio = SimpleNamespace(models=FakeModels(response))


class GeminiProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_key_fails_closed_without_provider_fallback(self):
        with self.assertRaisesRegex(RuntimeError, "GEMINI_API_KEY"):
            await generate_gemini_text(None, "gemini-3.8-flash", "write code", 100)

    async def test_returns_text_and_usage_metadata(self):
        response = SimpleNamespace(
            text="print('ok')",
            candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="STOP"))],
            usage_metadata=SimpleNamespace(
                prompt_token_count=10, candidates_token_count=5, total_token_count=15
            ),
        )
        result = await generate_gemini_text(
            FakeClient(response), "gemini-3.8-flash", "write code", 100,
            return_metadata=True,
        )
        self.assertEqual(result["content"], "print('ok')")
        self.assertEqual(result["finish_reason"], "STOP")
        self.assertEqual(result["usage"]["total_token_count"], 15)

    async def test_marks_truncated_response_for_continuation(self):
        response = SimpleNamespace(
            text="print('partial')",
            candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="MAX_TOKENS"))],
            usage_metadata=None,
        )
        result = await generate_gemini_text(
            FakeClient(response), "gemini-3.8-flash", "write code", 100,
            return_metadata=True,
        )
        self.assertEqual(result["finish_reason"], "length")


if __name__ == "__main__":
    unittest.main()