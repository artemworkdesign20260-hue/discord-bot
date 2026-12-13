import ast
import unittest
from pathlib import Path


class PublishedDeploymentSafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = Path(__file__).resolve().parents[1] / "main.py"
        cls.tree = ast.parse(path.read_text(encoding="utf-8"))
        cls.build = next(
            node for node in cls.tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "build_and_deploy_software_bot"
        )
        cls.order_model = next(
            node for node in cls.tree.body
            if isinstance(node, ast.ClassDef) and node.name == "Order"
        )

    def test_render_service_name_is_persisted_with_published_project_metadata(self):
        assignments = [
            node for node in ast.walk(self.build)
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == "order"
                and target.attr == "render_service_name"
                for target in node.targets
            )
        ]
        self.assertEqual(len(assignments), 1)
        self.assertIsInstance(assignments[0].value, ast.Name)
        self.assertEqual(assignments[0].value.id, "service_name")
        self.assertTrue(any(
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "render_service_name"
            for node in self.order_model.body
        ))

    def test_releases_token_when_order_save_fails_before_render_creation(self):
        metadata_assignment = next(
            node for node in ast.walk(self.build)
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == "order"
                and target.attr == "project_repo_path"
                for target in node.targets
            )
        )
        post_publish_save = None
        for node in ast.walk(self.build):
            if not isinstance(node, ast.Try) or node.lineno <= metadata_assignment.lineno:
                continue
            has_save = any(
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Name)
                and child.func.id == "save_order"
                for statement in node.body
                for child in ast.walk(statement)
            )
            if has_save and node.handlers:
                post_publish_save = node
                break
        self.assertIsNotNone(post_publish_save)
        release_calls = [
            child for handler in post_publish_save.handlers
            for statement in handler.body
            for child in ast.walk(statement)
            if isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id == "release_generated_discord_token"
        ]
        self.assertEqual(len(release_calls), 1)


if __name__ == "__main__":
    unittest.main()
