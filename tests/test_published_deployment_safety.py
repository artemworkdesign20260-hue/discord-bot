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

    def test_non_discord_readiness_does_not_claim_discord_gateway_verification(self):
        source = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        readiness = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "wait_for_generated_service_ready"
        )
        source_text = ast.unparse(readiness)
        self.assertIn("if require_discord_ready", source_text)
        self.assertIn("health endpoint підтверджує status=ok", source_text)
        self.assertIn("bot_id збігається з ID", source_text)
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
            and child.func.id == "release_token_before_render"
        ]
        self.assertGreaterEqual(len(release_calls), 1)


    def test_pre_render_cancellation_releases_unused_token_reservation(self):
        cancel_handlers = [
            handler
            for node in ast.walk(self.build)
            if isinstance(node, ast.Try)
            for handler in node.handlers
            if isinstance(handler.type, ast.Attribute)
            and isinstance(handler.type.value, ast.Name)
            and handler.type.value.id == "asyncio"
            and handler.type.attr == "CancelledError"
        ]
        release_calls = [
            child
            for handler in cancel_handlers
            for statement in handler.body
            for child in ast.walk(statement)
            if isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id == "release_token_before_render"
        ]
        self.assertGreaterEqual(
            len(release_calls), 3,
            "Publish, post-publish notification, and metadata-save cancellation must release the pre-Render reservation.",
        )

    def test_pre_render_reservation_release_helper_uses_order_token_pair(self):
        helper = next(
            node for node in self.build.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "release_token_before_render"
        )
        source = ast.unparse(helper)
        self.assertIn("release_generated_discord_token", source)
        self.assertIn("order.order_id", source)
        self.assertIn("GENERATED_DISCORD_TOKEN", source)



    def test_project_identifiers_are_saved_before_github_publish(self):
        publish_call = next(
            node for node in ast.walk(self.build)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "publish_files_atomically"
        )
        stage_assignment = next(
            node for node in ast.walk(self.build)
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == "order"
                and target.attr == "processing_stage"
                for target in node.targets
            )
            and isinstance(node.value, ast.Constant)
            and node.value.value == "github_publish"
        )
        self.assertLess(stage_assignment.lineno, publish_call.lineno)
        self.assertTrue(any(
            isinstance(node, ast.Await)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "save_order"
            and node.lineno < publish_call.lineno
            for node in ast.walk(self.build)
        ))

    def test_render_creation_stage_is_saved_before_render_api_call(self):
        render_call = next(
            node for node in ast.walk(self.build)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "deploy_project_to_render"
        )
        stage_assignment = next(
            node for node in ast.walk(self.build)
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == "order"
                and target.attr == "processing_stage"
                for target in node.targets
            )
            and isinstance(node.value, ast.Constant)
            and node.value.value == "render_create"
        )
        self.assertLess(stage_assignment.lineno, render_call.lineno)
        self.assertTrue(any(
            isinstance(node, ast.Await)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "save_order"
            and stage_assignment.lineno < node.lineno < render_call.lineno
            for node in ast.walk(self.build)
        ))



if __name__ == "__main__":
    unittest.main()
