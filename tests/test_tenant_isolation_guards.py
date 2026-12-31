import ast
from pathlib import Path
import unittest


class GeneratedTenantIsolationGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        cls.source = source_path.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)
        cls.deploy_function = next(
            node for node in cls.tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "build_and_deploy_software_bot"
        )

    @staticmethod
    def _contains_call(node, function_name):
        return any(
            isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id == function_name
            for child in ast.walk(node)
        )

    @staticmethod
    def _returns_false(node):
        return any(
            isinstance(child, ast.Return)
            and isinstance(child.value, ast.Constant)
            and child.value.value is False
            for child in ast.walk(node)
        )

    def test_bot2_is_blocked_before_generation_tokens_publication_and_render(self):
        statements = self.deploy_function.body
        bot2_guard_index = next(
            index for index, statement in enumerate(statements)
            if isinstance(statement, ast.If)
            and isinstance(statement.test, ast.Name)
            and statement.test.id == "bot2"
            and self._returns_false(statement)
        )
        protected_calls = (
            "generate_software_project",
            "request_generated_discord_token",
            "reserve_generated_discord_token",
            "publish_files_atomically",
            "deploy_project_to_render",
        )
        for function_name in protected_calls:
            call_index = next(
                index for index, statement in enumerate(statements)
                if self._contains_call(statement, function_name)
            )
            with self.subTest(function_name=function_name):
                self.assertLess(bot2_guard_index, call_index)

    def test_groq_dependent_projects_are_blocked_before_token_collection(self):
        statements = self.deploy_function.body
        groq_guard_index = next(
            index for index, statement in enumerate(statements)
            if isinstance(statement, ast.If)
            and self._contains_call(statement.test, "requires_groq_api_key")
            and self._returns_false(statement)
        )
        token_index = next(
            index for index, statement in enumerate(statements)
            if self._contains_call(statement, "request_generated_discord_token")
        )
        publish_index = next(
            index for index, statement in enumerate(statements)
            if self._contains_call(statement, "publish_files_atomically")
        )
        self.assertLess(groq_guard_index, token_index)
        self.assertLess(groq_guard_index, publish_index)

    def test_shared_tenant_credentials_are_not_forwarded(self):
        self.assertNotIn('os.getenv("BOT2_DATABASE_URL")', self.source)
        self.assertNotIn('render_env["DATABASE_URL"] = BOT2_DATABASE_URL', self.source)
        self.assertNotIn("GROX_BUILDER_GROQ_API_KEY", self.source)
        self.assertNotIn('render_env["GROQ_API_KEY"]', self.source)


if __name__ == "__main__":
    unittest.main()
