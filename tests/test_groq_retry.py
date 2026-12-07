import unittest

from groq_retry import is_groq_tpm_limit_error, parse_retry_delay_seconds


class GroqRetryHelpersTests(unittest.TestCase):
    def test_parses_numeric_seconds(self):
        self.assertEqual(parse_retry_delay_seconds("12"), 12)
        self.assertEqual(parse_retry_delay_seconds("1.5"), 2)

    def test_parses_compound_duration_headers(self):
        self.assertEqual(parse_retry_delay_seconds("1m30s"), 90)
        self.assertEqual(parse_retry_delay_seconds("2h"), 7200)
        self.assertEqual(parse_retry_delay_seconds("500ms"), 1)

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


if __name__ == "__main__":
    unittest.main()
