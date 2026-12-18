import ast
from pathlib import Path
import unittest


class RenderStartupRecoveryStatusTests(unittest.TestCase):
    def recovery_sql(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "recover_unlinked_render_services"
        )
        return [
            node.value
            for node in ast.walk(function)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
        ]

    def test_recovery_selects_interrupted_and_only_uncertain_render_create_errors(self):
        sql = self.recovery_sql()
        select_queries = [query for query in sql if "FROM grox_orders" in query]

        self.assertTrue(select_queries)
        query = "\n".join(select_queries)
        self.assertIn("status = 'INTERRUPTED'", query)
        self.assertIn("status = 'ERROR'", query)
        self.assertIn("payload->>'error_stage' = 'render_create'", query)
        self.assertIn("payload->>'render_creation_uncertain' = 'true'", query)

    def test_recovery_update_is_guarded_by_the_same_eligible_states(self):
        sql = self.recovery_sql()
        update_queries = [query for query in sql if "UPDATE grox_orders" in query]

        self.assertTrue(update_queries)
        query = "\n".join(update_queries)
        self.assertIn("status = 'INTERRUPTED'", query)
        self.assertIn("status = 'ERROR'", query)
        self.assertIn("payload->>'error_stage' = 'render_create'", query)
        self.assertIn("payload->>'render_creation_uncertain' = 'true'", query)

    def test_definitive_render_create_errors_are_not_recovered(self):
        sql = self.recovery_sql()
        query = "\n".join(query for query in sql if "FROM grox_orders" in query)
        self.assertIn("payload->>'render_creation_uncertain' = 'true'", query)


if __name__ == "__main__":
    unittest.main()
