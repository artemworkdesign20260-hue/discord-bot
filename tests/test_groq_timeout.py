import ast
from pathlib import Path
import unittest

from env_config import parse_int_setting


class GeminiTimeoutConfigurationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        cls.source = source_path.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)

    def test_gemini_timeout_has_independent_safe_default_and_bounds(self):
        assignment = next(
            node for node in self.tree.body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name)
                and target.id == "GEMINI_API_TIMEOUT_SECONDS"
                for target in node.targets
            )
        )
        call = assignment.value
        self.assertIsInstance(call, ast.Call)
        self.assertEqual(call.func.id, "parse_int_setting")
        self.assertEqual(call.args[1].value, 180)
        keywords = {item.arg: item.value.value for item in call.keywords}
        self.assertEqual(keywords, {"minimum": 10, "maximum": 600})

    def test_client_order_wait_timeout_remains_separate(self):
        self.assertIn("CLIENT_TIMEOUT =", self.source)
        self.assertIn("timeout=CLIENT_TIMEOUT", self.source)
        self.assertEqual(
            parse_int_setting("600", 600, minimum=30, maximum=86400),
            600,
        )
        self.assertNotEqual(
            parse_int_setting("700", 180, minimum=10, maximum=600),
            parse_int_setting("700", 600, minimum=30, maximum=86400),
        )

    def test_grox_requires_gemini_not_its_own_groq_credential(self):
        self.assertIn('"GEMINI_API_KEY": GEMINI_API_KEY', self.source)
        self.assertNotIn('"GROQ_API_KEY": GROQ_API_KEY', self.source)
        self.assertIn('os.getenv("GROX_BUILDER_GROQ_API_KEY")', self.source)


if __name__ == "__main__":
    unittest.main()
