import unittest
from types import SimpleNamespace

from gemini_provider import _is_transient_error, generate_gemini_text


class FakeModels:
    def __init__(self, response):
        self.response = response

    async def generate_content(self, **kwargs):
        return self.response


class FakeClient:
    def __init__(self, response):
        self.aio = SimpleNamespace(models=FakeModels(response))


class GeminiProviderTests(unittest.IsolatedAsyncioTestCase):
    def test_recognizes_standalone_transient_http_status(self):
        self.assertTrue(_is_transient_error(RuntimeError("HTTP 503 Service Unavailable")))

    def test_does_not_misclassify_larger_numeric_values_as_http_status(self):
        self.assertFalse(_is_transient_error(RuntimeError("provider reported numeric value 1500")))
        self.assertFalse(_is_transient_error(RuntimeError("request payload contains 5000 tokens")))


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