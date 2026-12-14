import unittest

from ai_provider_config import (
    ZAI_FREE_MODEL,
    build_chat_completion_request,
    is_retryable_provider_status,
    resolve_ai_provider_settings,
)


class AIProviderSettingsTests(unittest.TestCase):
    def test_defaults_to_zai_when_provider_is_not_explicitly_set(self):
        provider, model = resolve_ai_provider_settings({
            "ZAI_API_KEY": "present",
            "GROQ_MODEL": "groq-test-model",
        })
        self.assertEqual(provider, "zai")
        self.assertEqual(model, ZAI_FREE_MODEL)

    def test_selects_zai_only_when_explicitly_requested(self):
        provider, model = resolve_ai_provider_settings({
            "AI_PROVIDER": " ZAI ",
            "ZAI_MODEL": ZAI_FREE_MODEL,
        })
        self.assertEqual(provider, "zai")
        self.assertEqual(model, ZAI_FREE_MODEL)

    def test_rejects_non_free_zai_model(self):
        with self.assertRaises(ValueError):
            resolve_ai_provider_settings({
                "AI_PROVIDER": "zai",
                "ZAI_MODEL": "glm-4.7-flashx",
            })

    def test_invalid_zai_model_does_not_break_groq_fallback(self):
        provider, _ = resolve_ai_provider_settings({
            "AI_PROVIDER": "groq",
            "ZAI_MODEL": "paid-model",
        })
        self.assertEqual(provider, "groq")

    def test_rejects_unknown_provider(self):
        with self.assertRaises(ValueError):
            resolve_ai_provider_settings({"AI_PROVIDER": "other"})


class AIProviderRequestTests(unittest.TestCase):
    def test_zai_request_uses_free_model_endpoint_and_max_tokens(self):
        endpoint, headers, payload = build_chat_completion_request(
            "zai", ZAI_FREE_MODEL, "hello", 128, "test-secret"
        )
        self.assertEqual(endpoint, "https://api.z.ai/api/paas/v4/chat/completions")
        self.assertEqual(headers["Authorization"], "Bearer test-secret")
        self.assertEqual(payload["model"], ZAI_FREE_MODEL)
        self.assertEqual(payload["max_tokens"], 256)
        self.assertNotIn("max_completion_tokens", payload)
        self.assertEqual(payload["thinking"], {"type": "enabled"})

    def test_groq_request_keeps_groq_endpoint_and_token_field(self):
        endpoint, _, payload = build_chat_completion_request(
            "groq", "openai/gpt-oss-120b", "hello", 512, "test-secret"
        )
        self.assertEqual(endpoint, "https://api.groq.com/openai/v1/chat/completions")
        self.assertEqual(payload["max_completion_tokens"], 512)
        self.assertNotIn("max_tokens", payload)

    def test_zai_rejects_paid_or_unknown_model(self):
        with self.assertRaises(ValueError):
            build_chat_completion_request(
                "zai", "some-other-model", "hello", 512, "test-secret"
            )

    def test_request_rejects_missing_secret_or_prompt(self):
        with self.assertRaises(ValueError):
            build_chat_completion_request("zai", ZAI_FREE_MODEL, "hello", 512, "")
        with self.assertRaises(ValueError):
            build_chat_completion_request("zai", ZAI_FREE_MODEL, " ", 512, "test-secret")

    def test_zai_413_is_not_retried_but_transient_errors_are(self):
        self.assertFalse(is_retryable_provider_status("zai", 413))
        for status in (408, 425, 429, 500, 502, 503, 504):
            with self.subTest(status=status):
                self.assertTrue(is_retryable_provider_status("zai", status))

    def test_groq_keeps_its_tpm_413_retry_path(self):
        self.assertTrue(is_retryable_provider_status("groq", 413))


if __name__ == "__main__":
    unittest.main()
