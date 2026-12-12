import ast
from pathlib import Path
import unittest


class RenderReconciliationStartupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        cls.source = source_path.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)

    def function_source(self, name):
        node = next(
            item for item in self.tree.body
            if isinstance(item, ast.AsyncFunctionDef) and item.name == name
        )
        return ast.get_source_segment(self.source, node)

    def test_reconciliation_is_read_only_against_render(self):
        body = self.function_source("reconcile_render_creation_intents")
        self.assertIn('session.get(', body)
        self.assertNotIn('session.post(', body)
        self.assertNotIn('session.delete(', body)
        self.assertIn('find_matching_render_service(', body)

    def test_reconciliation_follows_render_cursor_pagination(self):
        body = self.function_source("reconcile_render_creation_intents")
        self.assertIn('for page_number in range(20):', body)
        self.assertIn('params["cursor"] = cursor', body)
        self.assertIn('last_item.get("cursor")', body)
        self.assertIn('next_cursor == cursor', body)
        self.assertIn('no orders changed.', body)

    def test_reconciliation_requires_all_persisted_project_identity_fields(self):
        body = self.function_source("reconcile_render_creation_intents")
        for field in ("render_service_name", "project_branch", "project_repo_path"):
            self.assertIn(field, body)
        self.assertIn("payload->>'render_creation_state' IN ('REQUESTED', 'UNCERTAIN')", body)
        self.assertIn("payload->>'render_service_name' = $4", body)

    def test_reconciliation_never_marks_order_completed(self):
        body = self.function_source("reconcile_render_creation_intents")
        self.assertNotIn("SET status", body)
        self.assertIn("Order status was not changed.", body)

    def test_database_initialization_invokes_best_effort_reconciliation(self):
        body = self.function_source("initialize_database")
        self.assertIn("await reconcile_render_creation_intents()", body)


if __name__ == "__main__":
    unittest.main()
