import ast
import asyncio
from pathlib import Path
import re
import unittest


def load_analyzer(response, github_token=None):
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "analyze_requirements"
    )
    module = ast.Module(body=[function], type_ignores=[])

    async def groq_request(*args, **kwargs):
        return response

    def ensure_supported_finish_reason(reason, stage):
        if reason not in {"stop", "length"}:
            raise RuntimeError(f"Unsupported finish reason: {reason}")

    namespace = {
        "re": re,
        "groq_request": groq_request,
        "ensure_supported_finish_reason": ensure_supported_finish_reason,
        "GITHUB_TOKEN": github_token,
    }
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["analyze_requirements"]


class AnalyzeRequirementsCredentialTests(unittest.TestCase):
    def run_analysis(self, question, github_token=None):
        response = {
            "content": (
                "READY: NO\n"
                f"QUESTION: {question}\n"
                "FINAL_TZ:"
            ),
            "finish_reason": "stop",
        }
        analyzer = load_analyzer(response, github_token)
        return asyncio.run(analyzer("Клієнт: Створи Discord-бота."))

    def test_ordinary_key_feature_question_is_not_a_credential_request(self):
        result = self.run_analysis(
            "Яка ключова функція має бути головною?"
        )
        self.assertFalse(result["ready"])
        self.assertIn("ключова функція", result["question"])
    def test_key_function_request_wording_is_not_a_credential_request(self):
        result = self.run_analysis(
            "Надайте ключову функцію для головного меню."
        )
        self.assertFalse(result["ready"])
        self.assertIn("ключову функцію", result["question"])

    def test_ready_yes_without_final_spec_is_rejected(self):
        response = {"content": "READY: YES\\nQUESTION:\\nFINAL_TZ:", "finish_reason": "stop"}
        with self.assertRaisesRegex(RuntimeError, "суперечливе READY"):
            asyncio.run(load_analyzer(response)("Клієнт: Створи бота."))

    def test_ready_yes_with_unanswered_question_is_rejected(self):
        response = {
            "content": "READY: YES\\nQUESTION: Яка назва?\\nFINAL_TZ: Команда /ping",
            "finish_reason": "stop",
        }
        with self.assertRaisesRegex(RuntimeError, "суперечливе READY"):
            asyncio.run(load_analyzer(response)("Клієнт: Створи бота."))

    def test_ready_no_with_final_spec_is_rejected(self):
        response = {
            "content": "READY: NO\\nQUESTION: Що має робити бот?\\nFINAL_TZ: Команда /ping",
            "finish_reason": "stop",
        }
        with self.assertRaisesRegex(RuntimeError, "суперечливе READY"):
            asyncio.run(load_analyzer(response)("Клієнт: Створи бота."))

    def test_missing_ready_marker_is_rejected(self):
        response = {"content": "QUESTION: Яка команда?\\nFINAL_TZ:", "finish_reason": "stop"}
        with self.assertRaisesRegex(RuntimeError, "некоректний формат"):
            asyncio.run(load_analyzer(response)("Клієнт: Створи бота."))

    def test_explicit_api_key_request_is_blocked_even_if_github_token_exists(self):
        result = self.run_analysis(
            "Надішліть API key для інтеграції.",
            github_token="configured-github-token",
        )
        self.assertFalse(result["ready"])
        self.assertEqual(result["final_tz"], "")
        self.assertIn("Секретні дані клієнта не потрібні", result["question"])


    def test_english_password_request_is_blocked(self):
        result = self.run_analysis("Please provide your password.")
        self.assertFalse(result["ready"])
        self.assertEqual(result["final_tz"], "")
        self.assertIn("Секретні дані клієнта не потрібні", result["question"])

    def test_english_token_request_is_blocked(self):
        result = self.run_analysis("Send me your token.")
        self.assertFalse(result["ready"])
        self.assertEqual(result["final_tz"], "")

    def test_english_secret_request_is_blocked(self):
        result = self.run_analysis("Please share the secret.")
        self.assertFalse(result["ready"])
        self.assertEqual(result["final_tz"], "")

    def test_explicit_password_request_is_blocked(self):
        result = self.run_analysis("Введіть пароль від сервісу.")
        self.assertFalse(result["ready"])
        self.assertEqual(result["final_tz"], "")


if __name__ == "__main__":
    unittest.main()
