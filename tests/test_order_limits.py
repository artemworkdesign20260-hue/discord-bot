import ast
import unittest
from pathlib import Path

from order_limits import reserve_order_slot, release_order_slot


class OrderSlotTests(unittest.TestCase):
    def setUp(self):
        self.active_orders = set()
        self.active_clients = {}

    def test_reserves_capacity_before_task_is_scheduled(self):
        self.assertEqual(
            reserve_order_slot(101, 7, self.active_orders, self.active_clients, 2),
            "reserved",
        )
        self.assertEqual(
            reserve_order_slot(102, 7, self.active_orders, self.active_clients, 2),
            "reserved",
        )
        self.assertEqual(self.active_clients[7], 2)

    def test_rejects_third_simultaneous_order_at_limit(self):
        reserve_order_slot(101, 7, self.active_orders, self.active_clients, 2)
        reserve_order_slot(102, 7, self.active_orders, self.active_clients, 2)
        self.assertEqual(
            reserve_order_slot(103, 7, self.active_orders, self.active_clients, 2),
            "limit",
        )
        self.assertNotIn(103, self.active_orders)

    def test_rejects_duplicate_message(self):
        reserve_order_slot(101, 7, self.active_orders, self.active_clients, 3)
        self.assertEqual(
            reserve_order_slot(101, 7, self.active_orders, self.active_clients, 3),
            "duplicate",
        )
        self.assertEqual(self.active_clients[7], 1)

    def test_limits_are_independent_per_client(self):
        reserve_order_slot(101, 7, self.active_orders, self.active_clients, 1)
        self.assertEqual(
            reserve_order_slot(102, 8, self.active_orders, self.active_clients, 1),
            "reserved",
        )

    def test_release_allows_next_order(self):
        reserve_order_slot(101, 7, self.active_orders, self.active_clients, 1)
        release_order_slot(101, 7, self.active_orders, self.active_clients)
        self.assertEqual(
            reserve_order_slot(102, 7, self.active_orders, self.active_clients, 1),
            "reserved",
        )

    def test_release_is_idempotent(self):
        reserve_order_slot(101, 7, self.active_orders, self.active_clients, 2)
        release_order_slot(101, 7, self.active_orders, self.active_clients)
        release_order_slot(101, 7, self.active_orders, self.active_clients)
        self.assertNotIn(101, self.active_orders)
        self.assertNotIn(7, self.active_clients)

    def test_duplicate_release_does_not_release_another_order(self):
        reserve_order_slot(101, 7, self.active_orders, self.active_clients, 2)
        reserve_order_slot(102, 7, self.active_orders, self.active_clients, 2)
        release_order_slot(101, 7, self.active_orders, self.active_clients)
        release_order_slot(101, 7, self.active_orders, self.active_clients)
        self.assertEqual(self.active_clients[7], 1)
        self.assertIn(102, self.active_orders)

    def test_process_order_finally_releases_before_discarding_message_id(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        process_order = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "process_order"
        )
        finalizers = [
            node for node in ast.walk(process_order)
            if isinstance(node, ast.Try) and node.finalbody
        ]
        self.assertEqual(len(finalizers), 1)
        finalizer_calls = [
            statement.value
            for statement in finalizers[0].finalbody
            if isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Call)
        ]
        call_names = [
            call.func.id if isinstance(call.func, ast.Name)
            else call.func.attr if isinstance(call.func, ast.Attribute)
            else ""
            for call in finalizer_calls
        ]
        self.assertIn("release_active_client_slot", call_names)
        self.assertIn("discard", call_names)
        self.assertLess(
            call_names.index("release_active_client_slot"),
            call_names.index("discard"),
        )


if __name__ == "__main__":
    unittest.main()
