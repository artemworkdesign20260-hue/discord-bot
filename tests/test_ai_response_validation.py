import unittest

from ai_response_validation import ensure_supported_finish_reason


class CompletionFinishReasonTests(unittest.TestCase):
    def test_accepts_normal_completion(self):
        self.assertIsNone(
            ensure_supported_finish_reason("stop", "тестову генерацію")
        )

    def test_accepts_length_only_for_bounded_continuation(self):
        self.assertIsNone(
            ensure_supported_finish_reason("length", "тестову генерацію")
        )

    def test_rejects_content_filter(self):
        with self.assertRaisesRegex(RuntimeError, "content_filter"):
            ensure_supported_finish_reason("content_filter", "тестову генерацію")

    def test_rejects_tool_calls(self):
        with self.assertRaisesRegex(RuntimeError, "tool_calls"):
            ensure_supported_finish_reason("tool_calls", "тестову генерацію")

    def test_rejects_missing_finish_reason(self):
        with self.assertRaisesRegex(RuntimeError, "None"):
            ensure_supported_finish_reason(None, "тестову генерацію")


if __name__ == "__main__":
    unittest.main()
