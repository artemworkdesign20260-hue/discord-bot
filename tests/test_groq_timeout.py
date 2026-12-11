import ast
from pathlib import Path
import unittest

from env_config import parse_int_setting


class GroqTimeoutConfigurationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        cls.source = source_path.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)

    def test_groq_http_client_uses_dedicated_timeout(self):
        calls = [
            node for node in ast.walk(self.tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "aiohttp"
            and node.func.attr == "ClientTimeout"
        ]
        self.assertTrue(calls, "Groq HTTP timeout must be configured explicitly.")
        self.assertTrue(any(
            keyword.arg == "total"
            and isinstance(keyword.value, ast.Name)
            and keyword.value.id == "GROQ_API_TIMEOUT_SECONDS"
            for call in calls
            for keyword in call.keywords
        ))

    def test_groq_timeout_has_independent_safe_default_and_bounds(self):
        assignment = next(
            node for node in self.tree.body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name)
                and target.id == "GROQ_API_TIMEOUT_SECONDS"
                for target in node.targets
            )
        )
        call = assignment.value
        self.assertIsInstance(call, ast.Call)
        self.assertIsInstance(call.func, ast.Name)
        self.assertEqual(call.func.id, "parse_int_setting")
        self.assertEqual(call.args[1].value, 120)
        keywords = {item.arg: item.value.value for item in call.keywords}
        self.assertEqual(keywords, {"minimum": 10, "maximum": 600})

    def test_groq_timeout_rejects_unreasonably_small_values_safely(self):
        self.assertEqual(
            parse_int_setting("9", 120, minimum=10, maximum=600),
            120,
        )

    def test_client_order_wait_timeout_remains_separate(self):
        self.assertIn("CLIENT_TIMEOUT =", self.source)
        self.assertIn("timeout=CLIENT_TIMEOUT", self.source)
        self.assertEqual(
            parse_int_setting("600", 600, minimum=30, maximum=86400),
            600,
        )
        self.assertNotEqual(
            parse_int_setting("700", 120, minimum=10, maximum=600),
            parse_int_setting("700", 600, minimum=30, maximum=86400),
        )


if __name__ == "__main__":
    unittest.main()
