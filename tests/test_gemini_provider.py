import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from gemini_provider import _is_transient_error, create_gemini_client, generate_gemini_text


class FakeModels:
    def __init__(self, response):
        self.response = response
        self.calls = 0

    async def generate_content(self, **kwargs):
        self.calls += 1
        if isinstance(self.response, list):
            item = self.response.pop(0)
        else:
            item = self.response
        if isinstance(item, Exception):
            raise item
        return item


class FakeClient:
    def __init__(self, response):
        self.aio = SimpleNamespace(models=FakeModels(response))


class GeminiProviderTests(unittest.IsolatedAsyncioTestCase):
    def test_gemini_client_disables_hidden_sdk_retries(self):
        from unittest.mock import Mock

        client = object()
        factory = Mock(return_value=client)
        result = create_gemini_client("test-api-key", client_factory=factory)

        self.assertIs(result, client)
        factory.assert_called_once()
        options = factory.call_args.kwargs["http_options"]
        self.assertEqual(options.retry_options.attempts, 1)

    def test_gemini_client_is_not_created_without_api_key(self):
        from unittest.mock import Mock

        factory = Mock()
        self.assertIsNone(create_gemini_client(None, client_factory=factory))
        factory.assert_not_called()

    def test_recognizes_standalone_transient_http_status(self):
        self.assertTrue(_is_transient_error(RuntimeError("HTTP 503 Service Unavailable")))

    def test_google_http_status_code_is_authoritative_for_retry_classification(self):
        permanent = RuntimeError("400 bad request; temporary-looking timeout text")
        permanent.code = 400
        transient = RuntimeError("429 quota exhausted")
        transient.code = 429
        self.assertFalse(_is_transient_error(permanent))
        self.assertTrue(_is_transient_error(transient))

    def test_httpx_connect_errors_remain_retryable_after_sdk_retries_are_disabled(self):
        class FakeConnectError(Exception):
            pass

        FakeConnectError.__module__ = "httpx"
        self.assertTrue(
            _is_transient_error(FakeConnectError("All connection attempts failed"))
        )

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


    async def test_preserves_leading_indentation_for_continuation_metadata(self):
        continuation = "    await bot.start(token, reconnect=True)\\n"
        response = SimpleNamespace(
            text=continuation,
            candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="STOP"))],
            usage_metadata=None,
        )
        result = await generate_gemini_text(
            FakeClient(response), "gemini-3.8-flash", "continue code", 100,
            return_metadata=True,
        )
        self.assertEqual(result["content"], continuation)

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

    async def test_honors_google_retry_after_header_without_shortening_it(self):
        valid = SimpleNamespace(
            text="print('ok')",
            candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="STOP"))],
            usage_metadata=None,
        )
        error = RuntimeError("429 RESOURCE_EXHAUSTED")
        error.code = 429
        error.response = SimpleNamespace(headers={"retry-after": "120"})
        models = FakeModels([error, valid])
        client = SimpleNamespace(aio=SimpleNamespace(models=models))
        with patch("gemini_provider.asyncio.sleep", new_callable=AsyncMock) as sleep, \
             patch("gemini_provider.random.uniform", return_value=0.25):
            result = await generate_gemini_text(
                client, "gemini-3.8-flash", "write code", 100, retries=1,
                return_metadata=True,
            )
        self.assertEqual(result["content"], "print('ok')")
        self.assertEqual(models.calls, 2)
        sleep.assert_awaited_once_with(120)

    async def test_honors_google_retry_after_ms_header(self):
        valid = SimpleNamespace(
            text="print('ok')",
            candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="STOP"))],
            usage_metadata=None,
        )
        error = RuntimeError("503 UNAVAILABLE")
        error.code = 503
        error.response = SimpleNamespace(headers={"retry-after-ms": "2500"})
        models = FakeModels([error, valid])
        client = SimpleNamespace(aio=SimpleNamespace(models=models))
        with patch("gemini_provider.asyncio.sleep", new_callable=AsyncMock) as sleep:
            await generate_gemini_text(
                client, "gemini-3.8-flash", "write code", 100, retries=1,
            )
        sleep.assert_awaited_once_with(3)

    async def test_gemini_retry_after_http_date_uses_server_date(self):
        from datetime import datetime, timezone
        from gemini_provider import _retry_after_seconds

        error = RuntimeError("429 RESOURCE_EXHAUSTED")
        error.response = SimpleNamespace(headers={
            "retry-after": "Fri, 25 Dec 2026 12:05:00 GMT"
        })
        now = datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(_retry_after_seconds(error, now=now), 300)

    async def test_pathological_retry_after_ms_and_huge_decimal_fail_closed(self):
        from gemini_provider import _retry_after_seconds

        for header_name, header_value in (
            ("retry-after-ms", "86400001"),
            ("retry-after-ms", "1e1000"),
            ("retry-after", "1e1000"),
            ("retry-after", "1e1000000000"),
        ):
            error = RuntimeError("429 RESOURCE_EXHAUSTED")
            error.response = SimpleNamespace(headers={header_name: header_value})
            with self.subTest(header_name=header_name, header_value=header_value):
                with self.assertRaisesRegex(ValueError, "24-hour wait"):
                    _retry_after_seconds(error)

    async def test_pathologically_long_decimal_retry_headers_fail_closed_before_parse(self):
        from gemini_provider import _retry_after_seconds

        for header_name, header_value in (
            ("retry-after-ms", "9" * 20_001),
            ("retry-after", "9" * 20_001),
        ):
            error = RuntimeError("429 RESOURCE_EXHAUSTED")
            error.response = SimpleNamespace(headers={header_name: header_value})
            with self.subTest(header_name=header_name):
                with self.assertRaisesRegex(ValueError, "24-hour wait"):
                    _retry_after_seconds(error)

    async def test_retry_after_ms_accepts_exact_24_hour_boundary(self):
        from gemini_provider import _retry_after_seconds

        error = RuntimeError("429 RESOURCE_EXHAUSTED")
        error.response = SimpleNamespace(headers={"retry-after-ms": "86400000"})
        self.assertEqual(_retry_after_seconds(error), 86_400)

    async def test_retry_after_ms_rejects_fractional_excess_over_24_hour_boundary(self):
        from gemini_provider import _retry_after_seconds

        error = RuntimeError("429 RESOURCE_EXHAUSTED")
        error.response = SimpleNamespace(headers={
            "retry-after-ms": "86400000.0000000000000000000001"
        })
        with self.assertRaisesRegex(ValueError, "24-hour wait"):
            _retry_after_seconds(error)

    async def test_pathological_gemini_retry_after_fails_closed(self):
        error = RuntimeError("429 RESOURCE_EXHAUSTED")
        error.response = SimpleNamespace(headers={"retry-after": "86401"})
        models = FakeModels([error, RuntimeError("must not retry")])
        client = SimpleNamespace(aio=SimpleNamespace(models=models))
        with patch("gemini_provider.asyncio.sleep", new_callable=AsyncMock):
            with self.assertRaisesRegex(ValueError, "24-hour wait"):
                await generate_gemini_text(
                    client, "gemini-3.8-flash", "write code", 100, retries=3,
                )
        self.assertEqual(models.calls, 1)

    async def test_retries_transient_provider_error_then_succeeds(self):
        valid = SimpleNamespace(
            text="print('ok')",
            candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="STOP"))],
            usage_metadata=None,
        )
        models = FakeModels([RuntimeError("HTTP 503 Service Unavailable"), valid])
        client = SimpleNamespace(aio=SimpleNamespace(models=models))
        with patch("gemini_provider.asyncio.sleep", new_callable=AsyncMock) as sleep, \
             patch("gemini_provider.random.uniform", return_value=0.25):
            result = await generate_gemini_text(
                client, "gemini-3.8-flash", "write code", 100, retries=2,
                return_metadata=True,
            )
        self.assertEqual(result["content"], "print('ok')")
        self.assertEqual(models.calls, 2)
        sleep.assert_awaited_once()

    async def test_does_not_retry_permanent_provider_error(self):
        models = FakeModels([RuntimeError("HTTP 401 Unauthorized"), RuntimeError("should not run")])
        client = SimpleNamespace(aio=SimpleNamespace(models=models))
        with patch("gemini_provider.asyncio.sleep", new_callable=AsyncMock) as sleep:
            with self.assertRaisesRegex(RuntimeError, "401 Unauthorized"):
                await generate_gemini_text(
                    client, "gemini-3.8-flash", "write code", 100, retries=3,
                )
        self.assertEqual(models.calls, 1)
        sleep.assert_not_awaited()

    async def test_rejects_truncated_response_when_metadata_is_not_requested(self):
        response = SimpleNamespace(
            text="print('partial')",
            candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="MAX_TOKENS"))],
            usage_metadata=None,
        )
        models = FakeModels(response)
        client = SimpleNamespace(aio=SimpleNamespace(models=models))
        with patch("gemini_provider.asyncio.sleep", new_callable=AsyncMock) as sleep:
            with self.assertRaisesRegex(RuntimeError, "обрізав відповідь"):
                await generate_gemini_text(
                    client, "gemini-3.8-flash", "write code", 100, retries=3,
                )
        self.assertEqual(models.calls, 1)
        sleep.assert_not_awaited()

    async def test_rejects_non_stop_finish_reason_even_with_nonempty_text(self):
        response = SimpleNamespace(
            text="print('partial but syntactically valid')",
            candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="SAFETY"))],
            usage_metadata=None,
        )
        models = FakeModels(response)
        client = SimpleNamespace(aio=SimpleNamespace(models=models))
        with patch("gemini_provider.asyncio.sleep", new_callable=AsyncMock) as sleep:
            with self.assertRaisesRegex(RuntimeError, "неприйнятною причиною"):
                await generate_gemini_text(
                    client, "gemini-3.8-flash", "write code", 100,
                    retries=3, return_metadata=True,
                )
        self.assertEqual(models.calls, 1)
        sleep.assert_not_awaited()

    async def test_rejects_missing_finish_reason_when_metadata_is_required(self):
        models = FakeModels(SimpleNamespace(
            text="print('unknown completion')", candidates=[], usage_metadata=None
        ))
        client = SimpleNamespace(aio=SimpleNamespace(models=models))
        with patch("gemini_provider.asyncio.sleep", new_callable=AsyncMock) as sleep:
            with self.assertRaisesRegex(RuntimeError, "не надав метадані завершення"):
                await generate_gemini_text(
                    client, "gemini-3.8-flash", "write code", 100,
                    retries=3, return_metadata=True,
                )
        self.assertEqual(models.calls, 1)
        sleep.assert_not_awaited()

    async def test_transient_retries_consume_the_shared_project_request_budget(self):
        models = FakeModels([
            RuntimeError("HTTP 503 Service Unavailable"),
            RuntimeError("HTTP 503 Service Unavailable"),
        ])
        client = SimpleNamespace(aio=SimpleNamespace(models=models))
        budget = {"remaining": 1}
        with patch("gemini_provider.asyncio.sleep", new_callable=AsyncMock):
            with self.assertRaisesRegex(RuntimeError, "ліміт реальних запитів Gemini"):
                await generate_gemini_text(
                    client, "gemini-3.8-flash", "write code", 100,
                    retries=3, request_budget=budget, return_metadata=True,
                )
        self.assertEqual(models.calls, 1)
        self.assertEqual(budget["remaining"], 0)

    async def test_persists_budget_debit_before_provider_call(self):
        response = SimpleNamespace(
            text="print('ok')",
            candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="STOP"))],
            usage_metadata=None,
        )
        client = FakeClient(response)
        budget = {"remaining": 2}
        observed = []

        async def persist(remaining):
            observed.append((remaining, client.aio.models.calls))

        result = await generate_gemini_text(
            client, "gemini-3.8-flash", "write code", 100,
            request_budget=budget, on_request=persist, return_metadata=True,
        )
        self.assertEqual(result["content"], "print('ok')")
        self.assertEqual(observed, [(1, 0)])
        self.assertEqual(client.aio.models.calls, 1)

    async def test_transient_budget_persistence_failure_is_not_retried_or_double_debited(self):
        client = FakeClient(SimpleNamespace(
            text="print('must not run')",
            candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="STOP"))],
            usage_metadata=None,
        ))
        budget = {"remaining": 3}
        persisted_values = []

        async def persist(remaining):
            persisted_values.append(remaining)
            raise asyncio.TimeoutError("database save timeout")

        with patch("gemini_provider.asyncio.sleep", new_callable=AsyncMock) as sleep:
            with self.assertRaisesRegex(asyncio.TimeoutError, "database save timeout"):
                await generate_gemini_text(
                    client, "gemini-3.8-flash", "write code", 100,
                    retries=3, request_budget=budget, on_request=persist,
                )

        self.assertEqual(persisted_values, [2])
        self.assertEqual(budget["remaining"], 2)
        self.assertEqual(client.aio.models.calls, 0)
        sleep.assert_not_awaited()

    async def test_provider_retry_persists_one_debit_for_each_actual_attempt(self):
        valid = SimpleNamespace(
            text="print('ok')",
            candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="STOP"))],
            usage_metadata=None,
        )
        models = FakeModels([RuntimeError("HTTP 503 Service Unavailable"), valid])
        client = SimpleNamespace(aio=SimpleNamespace(models=models))
        budget = {"remaining": 2}
        persisted_values = []

        async def persist(remaining):
            persisted_values.append((remaining, models.calls))

        with patch("gemini_provider.asyncio.sleep", new_callable=AsyncMock) as sleep, \
             patch("gemini_provider.random.uniform", return_value=0.25):
            result = await generate_gemini_text(
                client, "gemini-3.8-flash", "write code", 100,
                retries=2, request_budget=budget, on_request=persist,
                return_metadata=True,
            )

        self.assertEqual(result["content"], "print('ok')")
        self.assertEqual(persisted_values, [(1, 0), (0, 1)])
        self.assertEqual(models.calls, 2)
        self.assertEqual(budget["remaining"], 0)
        sleep.assert_awaited_once()

    async def test_failed_budget_persistence_prevents_provider_call(self):
        client = FakeClient(SimpleNamespace(
            text="print('must not run')",
            candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="STOP"))],
            usage_metadata=None,
        ))
        budget = {"remaining": 1}

        async def persist(_remaining):
            raise RuntimeError("database save failed")

        with self.assertRaisesRegex(RuntimeError, "database save failed"):
            await generate_gemini_text(
                client, "gemini-3.8-flash", "write code", 100,
                request_budget=budget, on_request=persist,
            )
        self.assertEqual(client.aio.models.calls, 0)
        self.assertEqual(budget["remaining"], 0)

    async def test_successful_provider_call_consumes_one_shared_budget_unit(self):
        response = SimpleNamespace(
            text="print('ok')",
            candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="STOP"))],
            usage_metadata=None,
        )
        budget = {"remaining": 2}
        result = await generate_gemini_text(
            FakeClient(response), "gemini-3.8-flash", "write code", 100,
            request_budget=budget, return_metadata=True,
        )
        self.assertEqual(result["content"], "print('ok')")
        self.assertEqual(budget["remaining"], 1)

    async def test_rejects_empty_response_without_retry(self):
        models = FakeModels(SimpleNamespace(text="  ", candidates=[], usage_metadata=None))
        client = SimpleNamespace(aio=SimpleNamespace(models=models))
        with patch("gemini_provider.asyncio.sleep", new_callable=AsyncMock) as sleep:
            with self.assertRaisesRegex(RuntimeError, "порожню"):
                await generate_gemini_text(
                    client, "gemini-3.8-flash", "write code", 100, retries=3,
                )
        self.assertEqual(models.calls, 1)
        sleep.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()