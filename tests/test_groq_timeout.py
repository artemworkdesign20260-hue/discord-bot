import ast
from pathlib import Path
import unittest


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

    def test_groq_timeout_has_independent_safe_default(self):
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
        self.assertEqual(call.func.id, "int")
        self.assertEqual(len(call.args), 1)
        env_call = call.args[0]
        self.assertIsInstance(env_call, ast.Call)
        self.assertIsInstance(env_call.func, ast.Attribute)
        self.assertEqual(env_call.func.attr, "getenv")
        self.assertEqual(env_call.args[0].value, "GROQ_API_TIMEOUT_SECONDS")
        self.assertEqual(env_call.args[1].value, "120")

    def test_groq_timeout_rejects_unreasonably_small_values(self):
        self.assertIn("if GROQ_API_TIMEOUT_SECONDS < 10:", self.source)

    def test_client_order_wait_timeout_remains_separate(self):
        self.assertIn("timeout=CLIENT_TIMEOUT", self.source)
        self.assertIn("GROQ_API_TIMEOUT_SECONDS must be at least 10 seconds", self.source)


if __name__ == "__main__":
    unittest.main()
