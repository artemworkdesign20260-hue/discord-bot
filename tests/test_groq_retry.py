import ast
from pathlib import Path
import unittest

from groq_retry import build_groq_messages, compute_groq_retry_delay, groq_retry_delay_hint, is_groq_tpm_limit_error, is_retryable_groq_error, is_retryable_groq_status, parse_retry_after_header, parse_retry_delay_seconds


class GroqRetryHelpersTests(unittest.TestCase):
    def test_builds_role_separated_messages_for_independent_review(self):
        self.assertEqual(
            build_groq_messages("inspect this code", "review securely"),
            [
                {"role": "system", "content": "review securely"},
                {"role": "user", "content": "inspect this code"},
            ],
        )

    def test_preserves_legacy_user_only_groq_requests(self):
        self.assertEqual(
            build_groq_messages("ordinary request"),
            [{"role": "user", "content": "ordinary request"}],
        )

    def test_rejects_empty_system_prompt_instead_of_silently_downgrading(self):
        with self.assertRaisesRegex(ValueError, "Системна інструкція"):
            build_groq_messages("inspect this code", "   ")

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

    def test_bounds_pathologically_long_numeric_retry_headers_before_decimal_parse(self):
        maximum = 2_147_483_647
        self.assertEqual(parse_retry_delay_seconds("9" * 20001), maximum)

    def test_rejects_invalid_duration_headers(self):
        self.assertIsNone(parse_retry_delay_seconds(None))
        self.assertIsNone(parse_retry_delay_seconds(""))
        self.assertIsNone(parse_retry_delay_seconds("soon"))
        self.assertIsNone(parse_retry_delay_seconds("1s30x"))

    def test_retry_after_http_date_is_parsed_against_an_explicit_clock(self):
        from datetime import datetime, timezone

        now = datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(
            parse_retry_after_header(
                "Fri, 25 Dec 2026 12:05:00 GMT", now=now
            ),
            300,
        )
        self.assertEqual(
            parse_retry_after_header(
                "Fri, 25 Dec 2026 11:59:00 GMT", now=now
            ),
            0,
        )
        self.assertIsNone(parse_retry_after_header("not a date"))

    def test_standard_retry_after_header_is_honored_for_generic_429_and_503(self):
        self.assertEqual(
            groq_retry_delay_hint(429, {"Retry-After": "300"}, "rate limit"),
            300,
        )
        self.assertEqual(
            groq_retry_delay_hint(503, {"retry-after": "1m30s"}, "service unavailable"),
            90,
        )

    def test_tpm_token_reset_header_remains_supported(self):
        self.assertEqual(
            groq_retry_delay_hint(
                429,
                {"x-ratelimit-reset-tokens": "2m"},
                "organization TPM limit reached",
            ),
            120,
        )
        self.assertEqual(
            groq_retry_delay_hint(413, {}, "tokens per minute limit exceeded"),
            60,
        )

    def test_non_throttling_errors_do_not_use_retry_after_header(self):
        self.assertIsNone(
            groq_retry_delay_hint(400, {"retry-after": "300"}, "bad request")
        )

    def test_retry_delay_never_shortens_long_provider_hints(self):
        self.assertEqual(compute_groq_retry_delay(3, retry_delay_hint=300), 300)
        self.assertEqual(compute_groq_retry_delay(3, retry_delay_hint=7200), 7200)
        self.assertEqual(
            compute_groq_retry_delay(3, retry_delay_hint=2_147_483_647),
            2_147_483_647,
        )

    def test_retry_delay_respects_long_body_hints_and_only_adds_positive_jitter(self):
        self.assertEqual(
            compute_groq_retry_delay(
                3, error_message="Please try again in 300s", jitter=0.5
            ),
            300.5,
        )
        self.assertEqual(
            compute_groq_retry_delay(
                3,
                retry_delay_hint=300,
                error_message="retry after 30s",
                jitter=0.5,
            ),
            300,
        )

    def test_retry_delay_parses_compound_durations_from_error_text(self):
        self.assertEqual(
            compute_groq_retry_delay(
                3, error_message="Please try again in 1m30s"
            ),
            90,
        )
        self.assertEqual(
            compute_groq_retry_delay(
                3, error_message="retry after 2h"
            ),
            7200,
        )

    def test_retry_delay_rejects_non_finite_or_boolean_inputs(self):
        for value in (True, float("inf"), float("nan"), -1):
            with self.subTest(value=value), self.assertRaises(ValueError):
                compute_groq_retry_delay(value)
        with self.assertRaises(ValueError):
            compute_groq_retry_delay(1, retry_delay_hint=True)

    def test_groq_request_uses_full_delay_and_chunked_wait(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "_groq_request_unlocked"
        )
        calls = [
            node for node in ast.walk(function)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        ]
        self.assertTrue(any(node.func.id == "compute_groq_retry_delay" for node in calls))
        self.assertTrue(any(node.func.id == "sleep_in_chunks" for node in calls))
        self.assertFalse(any(
            node.func.id == "min"
            and len(node.args) == 2
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == "delay"
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value == 120
            for node in calls
        ))

    def test_retry_delay_fails_closed_for_fractional_excess_without_float_rounding(self):
        exact_boundary = "86400"
        fractional_excess = "86400.0000000000000001"
        self.assertEqual(parse_retry_delay_seconds(exact_boundary), 86_400)
        self.assertEqual(parse_retry_delay_seconds(fractional_excess), 86_401)
        self.assertEqual(
            groq_retry_delay_hint(429, {"retry-after": exact_boundary}, "rate limit"),
            86_400,
        )
        self.assertEqual(
            groq_retry_delay_hint(429, {"retry-after": fractional_excess}, "rate limit"),
            86_401,
        )
        with self.assertRaisesRegex(ValueError, "24-hour wait"):
            compute_groq_retry_delay(
                1, error_message=f"Please try again in {fractional_excess}s"
            )
        with self.assertRaisesRegex(ValueError, "24-hour wait"):
            compute_groq_retry_delay(
                1,
                retry_delay_hint=groq_retry_delay_hint(
                    429, {"retry-after": fractional_excess}, "rate limit"
                ),
            )

    def test_retry_delay_fails_closed_for_pathological_waits(self):
        self.assertEqual(
            compute_groq_retry_delay(1, retry_delay_hint=86_400),
            86_400,
        )
        with self.assertRaisesRegex(ValueError, "24-hour wait"):
            compute_groq_retry_delay(1, retry_delay_hint=86_401)
        with self.assertRaisesRegex(ValueError, "24-hour wait"):
            compute_groq_retry_delay(
                1, error_message="Please try again in 100000h"
            )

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
