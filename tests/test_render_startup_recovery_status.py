import ast
from pathlib import Path
import unittest


class RenderStartupRecoveryStatusTests(unittest.TestCase):
    def test_recovery_select_only_considers_interrupted_orders(self):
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
        self.assertTrue(any("WHERE status = 'INTERRUPTED'" in query for query in sql))

    def test_recovery_update_cannot_overwrite_terminal_order_statuses(self):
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
        self.assertTrue(any("AND status = 'INTERRUPTED'" in query for query in sql))


    def test_recovery_paginates_all_unlinked_orders_by_monotonic_order_id(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "recover_unlinked_render_services"
        )
        queries = [
            node.value
            for node in ast.walk(function)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and "FROM grox_orders" in node.value
        ]

        self.assertEqual(len(queries), 2)
        for query in queries:
            self.assertIn("AND order_id > $1", query)
            self.assertIn("ORDER BY order_id ASC", query)
            self.assertIn("LIMIT 100", query)

    def test_recovery_counts_every_page_before_deciding_to_retry(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "recover_unlinked_render_services"
        )
        source = ast.get_source_segment(source_path.read_text(encoding="utf-8"), function)

        self.assertIn("checked_count += len(rows)", source)
        self.assertIn("return recovered_count < checked_count", source)
        self.assertIn("while rows:", source)


if __name__ == "__main__":
    unittest.main()
