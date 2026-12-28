import ast
from pathlib import Path
import unittest


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


class SandboxDeploymentIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.main_source = (REPOSITORY_ROOT / "main.py").read_text(encoding="utf-8")
        cls.main_tree = ast.parse(cls.main_source)
        cls.deploy_function = next(
            node for node in cls.main_tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "build_and_deploy_software_bot"
        )

    def test_sandbox_self_test_runs_before_any_render_creation(self):
        sandbox_calls = [
            node for node in ast.walk(self.deploy_function)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "run_generated_project_self_test"
        ]
        render_calls = [
            node for node in ast.walk(self.deploy_function)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "deploy_project_to_render"
        ]
        self.assertEqual(len(sandbox_calls), 1)
        self.assertEqual(len(render_calls), 1)
        self.assertLess(sandbox_calls[0].lineno, render_calls[0].lineno)

    def test_sandbox_execution_is_unconditional_for_every_generated_discord_bot(self):
        sandbox_calls = [
            node for node in ast.walk(self.deploy_function)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "run_generated_project_self_test"
        ]
        self.assertEqual(len(sandbox_calls), 1)
        guarded_calls = [
            node for node in ast.walk(self.deploy_function)
            if isinstance(node, ast.If)
            and isinstance(node.test, ast.Name)
            and node.test.id == "bot2"
            and any(
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Name)
                and child.func.id == "run_generated_project_self_test"
                for statement in node.body
                for child in ast.walk(statement)
            )
        ]
        self.assertEqual(guarded_calls, [])

    def test_sandbox_failure_marks_order_failed_and_releases_token(self):
        source = ast.get_source_segment(self.main_source, self.deploy_function)
        self.assertIn('order.error_stage = "sandbox_self_test"', source)
        self.assertIn('order.status = "ERROR"', source)
        self.assertIn("release_generated_discord_token", source)
        self.assertIn("Render-сервіс не створювався", source)

    def test_sandbox_dispatch_uses_published_commit_sha(self):
        source = ast.get_source_segment(self.main_source, self.deploy_function)
        self.assertIn('publish_result["commit"]', source)
        self.assertIn("uuid.uuid4().hex", source)


if __name__ == "__main__":
    unittest.main()
