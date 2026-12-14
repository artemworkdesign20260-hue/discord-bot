import ast
import asyncio
from pathlib import Path
import re
import unittest


def load_compactor(response):
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "compact_final_requirements"
    )
    module = ast.Module(body=[function], type_ignores=[])
    calls = []

    async def groq_request(prompt, max_output_tokens, return_metadata):
        calls.append(prompt)
        return response

    def ensure_supported_finish_reason(reason, context):
        if reason not in {"stop", "length"}:
            raise RuntimeError(f"Unsupported finish reason: {reason}")

    namespace = {
        "re": re,
        "MAX_TASK_LENGTH": 12000,
        "groq_request": groq_request,
        "ensure_supported_finish_reason": ensure_supported_finish_reason,
        "print": lambda *args, **kwargs: None,
    }
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["compact_final_requirements"], calls


class CompactFinalRequirementsTests(unittest.TestCase):
    def test_prompt_uses_draft_only_as_verified_cross_check(self):
        compact, calls = load_compactor({
            "content": "FINAL_TZ:\n- Команда /ping",
            "finish_reason": "stop",
        })
        result = asyncio.run(compact(
            "Клієнт: Створи бота з командою /ping.",
            "Чернетка: команда /ping",
        ))

        self.assertEqual(result, "- Команда /ping")
        self.assertEqual(len(calls), 1)
        self.assertIn("Чернетка: команда /ping", calls[0])
        self.assertIn("лише допоміжний список", calls[0])
        self.assertIn("перевагу має повідомлення клієнта", calls[0])
        self.assertIn("залишай лише підтверджене", calls[0])

    def test_fallback_excludes_grox_questions_and_keeps_client_messages(self):
        compact, calls = load_compactor({
            "content": "NEEDS_MORE_SPACE",
            "finish_reason": "stop",
        })
        result = asyncio.run(compact(
            "Клієнт: Створи бота з /ping.\\n\\n"
            "Grox: Чи потрібна команда /ban?\\n\\n"
            "Клієнт: Ні, лише /ping.",
            "Чернетка: /ping",
        ))

        self.assertIn("Створи бота з /ping.", result)
        self.assertIn("Ні, лише /ping.", result)
        self.assertNotIn("Чи потрібна команда /ban?", result)
        self.assertNotIn("Grox:", result)

    def test_prompt_keeps_conversation_as_single_source_of_truth(self):
        compact, calls = load_compactor({
            "content": "FINAL_TZ:\n- Лише підтверджена функція",
            "finish_reason": "stop",
        })
        asyncio.run(compact(
            "Клієнт: Додай /ping.",
            "Чернетка: Додай /ping та /ban.",
        ))

        self.assertIn("Клієнт: Додай /ping.", calls[0])
        self.assertIn("Чернетка: Додай /ping та /ban.", calls[0])
        self.assertIn("єдине першоджерело вимог", calls[0])


if __name__ == "__main__":
    unittest.main()
