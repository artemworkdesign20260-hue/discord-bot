import ast
import unittest
from pathlib import Path


class RenderReconciliationFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
        cls.tree = ast.parse(source)
        cls.deploy = next(
            node for node in cls.tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "deploy_project_to_render"
        )

    def test_lookup_checks_exact_identity_fields(self):
        lookup = next(
            node for node in ast.walk(self.deploy)
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "find_existing_service"
        )
        source = ast.unparse(lookup)
        for expected in ("('name', service_name)", "('ownerId', owner_id)", "('type', 'web_service')", "('limit', '100')"):
            with self.subTest(expected=expected):
                self.assertIn(expected, source)
        self.assertIn("find_existing_render_service", source)

    def test_existing_service_lookup_precedes_creation_post(self):
        lookup_call = next(
            node for node in ast.walk(self.deploy)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "find_existing_service"
        )
        post_call = next(
            node for node in ast.walk(self.deploy)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "session"
            and node.func.attr == "post"
        )
        self.assertLess(lookup_call.lineno, post_call.lineno)

    def test_uncertain_post_error_triggers_lookup_not_another_post(self):
        handlers = [
            node for node in ast.walk(self.deploy)
            if isinstance(node, ast.ExceptHandler)
            and isinstance(node.type, ast.Name)
            and node.type.id == "RenderServiceCreationError"
        ]
        handler = next(
            node for node in handlers
            if any(
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Name)
                and call.func.id == "find_existing_service"
                for statement in node.body for call in ast.walk(statement)
            )
        )
        handler_calls = [
            call for statement in handler.body for call in ast.walk(statement)
            if isinstance(call, ast.Call)
        ]
        self.assertFalse(any(
            isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == "session"
            and call.func.attr == "post"
            for call in handler_calls
        ))

    def test_conflicting_service_name_is_treated_as_uncertain(self):
        source = ast.unparse(self.deploy)
        self.assertIn("except RenderServiceConflictError", source)
        self.assertIn("creation_uncertain=True", source)


    def test_creation_started_callback_runs_before_render_post(self):
        post_call = next(
            node for node in ast.walk(self.deploy)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "session"
            and node.func.attr == "post"
        )
        callback_call = next(
            node for node in ast.walk(self.deploy)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "on_render_service_may_exist"
        )
        callback_calls = sorted(
            (
                node for node in ast.walk(self.deploy)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "on_render_service_may_exist"
            ),
            key=lambda node: node.lineno,
        )
        self.assertEqual(len(callback_calls), 2)
        self.assertLess(callback_call.lineno, post_call.lineno)
        self.assertLess(callback_calls[-1].lineno, post_call.lineno)

    def test_render_preflight_cancellation_releases_token_but_post_cancellation_retains_it(self):
        source = ast.unparse(self.build_function())
        self.assertIn("if not render_service_may_exist", source)
        self.assertIn("await release_token_before_render()", source)
        self.assertIn("Discord token reservation retained for reconciliation", source)

    def build_function(self):
        return next(
            node for node in self.tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "build_and_deploy_software_bot"
        )



if __name__ == "__main__":
    unittest.main()
