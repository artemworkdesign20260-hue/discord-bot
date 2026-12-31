import unittest

from groq_retry import is_groq_tpm_limit_error, is_retryable_groq_error, is_retryable_groq_status, parse_retry_delay_seconds


class GroqRetryHelpersTests(unittest.TestCase):
    def test_metadata_response_preserves_exact_content_boundaries(self):
        from groq_retry import format_groq_response

        content = '{"summary":"Plan with '
        result = format_groq_response(
            content, "length", {"total_tokens": 10}, True
        )
        self.assertEqual(result["content"], content)
        self.assertEqual(result["finish_reason"], "length")

    def test_rejects_unknown_or_missing_finish_reason(self):
        from groq_retry import format_groq_response

        for reason in (None, "tool_calls", "content_filter", "function_call", "unknown"):
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(RuntimeError, "неприйнятною або невідомою"):
                    format_groq_response("partial", reason, {}, True)

    def test_rejects_empty_or_non_string_content(self):
        from groq_retry import format_groq_response

        for content in ("", "   ", None, 123, {"text": "not a string"}):
            with self.subTest(content=content):
                with self.assertRaisesRegex(RuntimeError, "порожній або некоректний вміст"):
                    format_groq_response(content, "stop", {}, True)

    def test_rejects_truncated_response_without_metadata_opt_in(self):
        from groq_retry import format_groq_response

        with self.assertRaisesRegex(RuntimeError, "обрізав відповідь"):
            format_groq_response("partial", "length", {}, False)

    def test_non_metadata_response_remains_trimmed(self):
        from groq_retry import format_groq_response

        self.assertEqual(
            format_groq_response("  ordinary response  ", "stop", {}, False),
            "ordinary response",
        )

    def test_parses_numeric_seconds(self):
        self.assertEqual(parse_retry_delay_seconds("12"), 12)
        self.assertEqual(parse_retry_delay_seconds("1.5"), 2)

    def test_parses_compound_duration_headers(self):
        self.assertEqual(parse_retry_delay_seconds("1m30s"), 90)
        self.assertEqual(parse_retry_delay_seconds("2h"), 7200)
        self.assertEqual(parse_retry_delay_seconds("500ms"), 1)

    def test_bounds_extremely_large_numeric_retry_values(self):
        maximum = 2_147_483_647
        self.assertEqual(parse_retry_delay_seconds("9" * 10000), maximum)
        self.assertEqual(parse_retry_delay_seconds("9" * 1000 + "h"), maximum)

    def test_rejects_invalid_duration_headers(self):
        self.assertIsNone(parse_retry_delay_seconds(None))
        self.assertIsNone(parse_retry_delay_seconds(""))
        self.assertIsNone(parse_retry_delay_seconds("soon"))
        self.assertIsNone(parse_retry_delay_seconds("1s30x"))

    def test_detects_only_explicit_tpm_rate_limit_errors(self):
        self.assertTrue(is_groq_tpm_limit_error(413, "tokens per minute limit exceeded"))
        self.assertTrue(is_groq_tpm_limit_error(429, "Organization TPM limit reached"))
        self.assertFalse(is_groq_tpm_limit_error(413, "request payload too large"))
        self.assertFalse(is_groq_tpm_limit_error(400, "TPM limit exceeded"))

    def test_retries_transient_http_statuses_including_internal_server_error(self):
        for status in (408, 413, 425, 429, 500, 502, 503, 504):
            with self.subTest(status=status):
                self.assertTrue(is_retryable_groq_status(status))

    def test_does_not_retry_permanent_http_statuses(self):
        for status in (400, 401, 403, 404, 422):
            with self.subTest(status=status):
                self.assertFalse(is_retryable_groq_status(status))

    def test_rejects_non_integer_http_status_values(self):
        self.assertFalse(is_retryable_groq_status(True))
        self.assertFalse(is_retryable_groq_status("500"))

    def test_retries_413_only_for_explicit_tpm_limit(self):
        self.assertTrue(
            is_retryable_groq_error(413, "Request exceeded tokens per minute limit")
        )
        self.assertTrue(
            is_retryable_groq_error(413, "Organization TPM limit reached")
        )
        self.assertFalse(
            is_retryable_groq_error(413, "Request payload too large")
        )
        self.assertFalse(
            is_retryable_groq_error(413, "Content length exceeds maximum")
        )

    def test_other_transient_statuses_remain_retryable(self):
        self.assertTrue(is_retryable_groq_error(429, "rate limit"))
        self.assertTrue(is_retryable_groq_error(503, "unavailable"))
        self.assertFalse(is_retryable_groq_error(400, "bad request"))


if __name__ == "__main__":
    unittest.main()
