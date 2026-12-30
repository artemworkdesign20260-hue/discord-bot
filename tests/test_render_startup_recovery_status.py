import ast
from pathlib import Path
import unittest


class RenderStartupRecoveryStatusTests(unittest.TestCase):
    def test_recovery_selects_interrupted_and_identity_persistence_error_orders(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "recover_unlinked_render_services"
        )
        sql = [
            node.value
            for node in ast.walk(function)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and "FROM grox_orders" in node.value
        ]

        self.assertTrue(sql)
        self.assertTrue(any(
            "status = 'INTERRUPTED'" in query
            and "status = 'ERROR'" in query
            and "persist_render_identity" in query
            for query in sql
        ))

    def test_recovery_updates_only_interrupted_or_identity_persistence_errors(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "recover_unlinked_render_services"
        )
        sql = [
            node.value
            for node in ast.walk(function)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and "UPDATE grox_orders" in node.value
        ]

        self.assertTrue(sql)
        self.assertTrue(any(
            "status = 'INTERRUPTED'" in query
            and "status = 'ERROR'" in query
            and "persist_render_identity" in query
            for query in sql
        ))


if __name__ == "__main__":
    unittest.main()
