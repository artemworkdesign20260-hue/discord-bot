import unittest

from ai_provider_config import ZAI_FREE_MODEL, resolve_ai_provider_settings


class AIProviderSettingsTests(unittest.TestCase):
    def test_defaults_to_groq_even_when_zai_key_is_present(self):
        provider, model = resolve_ai_provider_settings({
            "ZAI_API_KEY": "present",
            "GROQ_MODEL": "groq-test-model",
        })
        self.assertEqual(provider, "groq")
        self.assertEqual(model, "groq-test-model")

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


if __name__ == "__main__":
    unittest.main()
