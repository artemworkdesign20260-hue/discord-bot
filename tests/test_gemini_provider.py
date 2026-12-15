import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from gemini_provider import generate_gemini_text


class GeminiProviderTests(unittest.IsolatedAsyncioTestCase):
    def make_client(self, response=None, side_effect=None):
        models = SimpleNamespace(
            generate_content=AsyncMock(return_value=response, side_effect=side_effect)
        )
        return SimpleNamespace(aio=SimpleNamespace(models=models)), models.generate_content

    async def test_returns_text_and_passes_model_prompt_and_output_limit(self):
        response = SimpleNamespace(
            text="  generated answer  ",
            candidates=[],
            usage_metadata=None,
        )
        client, call = self.make_client(response=response)
        result = await generate_gemini_text(
            client, "gemini-3.7-flash", "make a bot", 4096
        )
        self.assertEqual(result, "generated answer")
        self.assertEqual(call.await_args.kwargs["model"], "gemini-3.7-flash")
        self.assertEqual(call.await_args.kwargs["contents"], "make a bot")
        self.assertEqual(
            call.await_args.kwargs["config"].max_output_tokens, 4096
        )

    async def test_returns_usage_metadata_when_requested(self):
        response = SimpleNamespace(
            text="answer",
            candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="STOP"))],
            usage_metadata=SimpleNamespace(
                prompt_token_count=12,
                candidates_token_count=34,
                total_token_count=46,
            ),
        )
        client, _ = self.make_client(response=response)
        result = await generate_gemini_text(
            client, "gemini-3.7-flash", "prompt", 100, return_metadata=True
        )
        self.assertEqual(result["content"], "answer")
        self.assertEqual(result["finish_reason"], "STOP")
        self.assertEqual(result["usage"]["total_token_count"], 46)

    async def test_rejects_truncated_output_unless_metadata_is_requested(self):
        response = SimpleNamespace(
            text="partial",
            candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="MAX_TOKENS"))],
            usage_metadata=None,
        )
        client, _ = self.make_client(response=response)
        with self.assertRaisesRegex(RuntimeError, "обрізав відповідь"):
            await generate_gemini_text(
                client, "gemini-3.7-flash", "prompt", 100
            )

    async def test_retries_temporary_429_then_succeeds(self):
        response = SimpleNamespace(text="ok", candidates=[], usage_metadata=None)
        client, call = self.make_client(
            side_effect=[RuntimeError("HTTP 429 resource exhausted"), response]
        )
        with patch("gemini_provider.asyncio.sleep", new=AsyncMock()):
            result = await generate_gemini_text(
                client, "gemini-3.7-flash", "prompt", 100, retries=1
            )
        self.assertEqual(result, "ok")
        self.assertEqual(call.await_count, 2)

    async def test_does_not_retry_permanent_auth_error(self):
        client, call = self.make_client(side_effect=RuntimeError("HTTP 401 invalid API key"))
        with self.assertRaisesRegex(RuntimeError, "401"):
            await generate_gemini_text(
                client, "gemini-3.7-flash", "prompt", 100, retries=4
            )
        self.assertEqual(call.await_count, 1)

    async def test_rejects_empty_prompt(self):
        client, call = self.make_client()
        with self.assertRaisesRegex(ValueError, "Порожній запит"):
            await generate_gemini_text(client, "gemini-3.7-flash", " ", 100)
        call.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
