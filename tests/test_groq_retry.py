import unittest

from groq_retry import (is_groq_tpm_limit_error, is_retryable_groq_status,\n                        parse_retry_delay_seconds, provider_retry_delay_hint)


class GroqRetryHelpersTests(unittest.TestCase):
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

    def test_provider_retry_after_is_honored_for_zai_5xx(self):
        self.assertEqual(
            provider_retry_delay_hint({"Retry-After": "45"}, "zai", 503),
            45,
        )

    def test_groq_tpm_reset_header_remains_supported(self):
        self.assertEqual(
            provider_retry_delay_hint(
                {"x-ratelimit-reset-tokens": "1m30s"},
                "groq",
                413,
                is_tpm_limit=True,
            ),
            90,
        )

    def test_429_uses_safe_default_when_no_header_exists(self):
        self.assertEqual(provider_retry_delay_hint({}, "zai", 429), 60)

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


if __name__ == "__main__":
    unittest.main()
