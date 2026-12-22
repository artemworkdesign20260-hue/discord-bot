import ast
from pathlib import Path
import unittest


SOURCE = Path(__file__).resolve().parents[1] / "main.py"


class DiscordOrderLeaseRuntimeWiringTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = SOURCE.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)
        cls.functions = {
            node.name: node
            for node in cls.tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }

    def test_process_order_claims_and_supervises_a_database_lease(self):
        node = self.functions["process_order"]
        calls = [
            child for child in ast.walk(node)
            if isinstance(child, ast.Call)
        ]
        call_names = {
            child.func.id if isinstance(child.func, ast.Name)
            else child.func.attr if isinstance(child.func, ast.Attribute)
            else None
            for child in calls
        }
        self.assertIn("claim", call_names)
        self.assertIn("start_heartbeat", call_names)
        self.assertIn("save", call_names)
        self.assertIn("OrderLeaseWriter", call_names)
        self.assertNotIn("save_order", call_names)

    def test_worker_helpers_receive_writer_and_do_not_bypass_it(self):
        for name in ("discover_requirements", "build_and_deploy_software_bot"):
            with self.subTest(function=name):
                node = self.functions[name]
                args = {arg.arg for arg in node.args.args}
                self.assertIn("order_writer", args)
                calls = [
                    child for child in ast.walk(node)
                    if isinstance(child, ast.Call)
                ]
                call_names = {
                    child.func.id if isinstance(child.func, ast.Name)
                    else child.func.attr if isinstance(child.func, ast.Attribute)
                    else None
                    for child in calls
                }
                self.assertIn("save", call_names)
                self.assertNotIn("save_order", call_names)

    def test_process_passes_writer_to_each_persisting_worker_helper(self):
        node = self.functions["process_order"]
        calls = [
            child for child in ast.walk(node)
            if isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id in {"discover_requirements", "build_and_deploy_software_bot"}
        ]
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertTrue(any(
                isinstance(keyword.value, ast.Name)
                and keyword.arg == "order_writer"
                and keyword.value.id == "order_writer"
                for keyword in call.keywords
            ))

    def test_heartbeat_stops_immediately_after_completed_terminal_cas(self):
        node = self.functions["process_order"]
        calls = [
            child for child in ast.walk(node)
            if isinstance(child, ast.Call)
            and isinstance(child.func, ast.Attribute)
        ]
        terminal_save = next(
            child for child in node.body
            if isinstance(child, ast.Assign)
            and any(
                isinstance(target, ast.Attribute)
                and target.attr == "status"
                for target in child.targets
            )
            and isinstance(child.value, ast.Constant)
            and child.value.value == "COMPLETED"
        )
        terminal_save_index = node.body.index(terminal_save)
        save_statement = node.body[terminal_save_index + 1]
        self.assertIsInstance(save_statement, ast.Expr)
        self.assertIsInstance(save_statement.value, ast.Await)
        self.assertIsInstance(save_statement.value.value, ast.Call)
        self.assertEqual(save_statement.value.value.func.attr, "save")

        stop_statement = node.body[terminal_save_index + 2]
        self.assertIsInstance(stop_statement, ast.Expr)
        self.assertIsInstance(stop_statement.value, ast.Await)
        self.assertIsInstance(stop_statement.value.value, ast.Call)
        self.assertEqual(stop_statement.value.value.func.attr, "stop_heartbeat")

        source = ast.get_source_segment(self.source, node)
        self.assertLess(source.index("await lease_context.stop_heartbeat()"),
                        source.index("# SITE PREVIEW"))
        self.assertLess(source.index("await lease_context.stop_heartbeat()"),
                        source.index("await post_delivery_conversation("))

    def test_ownership_loss_skips_notifications_and_finally_writes(self):
        node = self.functions["process_order"]
        handlers = [
            child for child in ast.walk(node)
            if isinstance(child, ast.ExceptHandler)
            and isinstance(child.type, ast.Name)
            and child.type.id == "OrderLeaseOwnershipLost"
        ]
        self.assertEqual(len(handlers), 1)
        handler_source = ast.get_source_segment(self.source, handlers[0])
        self.assertIn("lease_ownership_lost = True", handler_source)
        self.assertNotIn("retry_discord_request", handler_source)
        self.assertNotIn("save_order", handler_source)

        finalizer = ast.get_source_segment(self.source, node)
        self.assertIn("not lease_ownership_lost", finalizer)
        self.assertIn("lease_context.lost", finalizer)

    def test_deployment_ownership_loss_bypasses_inner_process_error_handler(self):
        node = self.functions["process_order"]
        calls = [
            child for child in ast.walk(node)
            if isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id == "build_and_deploy_software_bot"
        ]
        self.assertEqual(len(calls), 1)
        deployment_try = next(
            child for child in ast.walk(node)
            if isinstance(child, ast.Try)
            and any(
                isinstance(statement, ast.Expr)
                and isinstance(statement.value, ast.Await)
                and isinstance(statement.value.value, ast.Call)
                and isinstance(statement.value.value.func, ast.Name)
                and statement.value.value.func.id == "build_and_deploy_software_bot"
                for statement in child.body
            )
        )
        handlers = deployment_try.handlers
        self.assertGreaterEqual(len(handlers), 2)
        first = handlers[0]
        self.assertIsInstance(first.type, ast.Name)
        self.assertEqual(first.type.id, "OrderLeaseOwnershipLost")
        first_source = ast.get_source_segment(self.source, first)
        self.assertIn("raise", first_source)
        self.assertNotIn("retry_discord_request", first_source)
        self.assertNotIn("order.status", first_source)
        self.assertIsInstance(handlers[1].type, ast.Name)
        self.assertEqual(handlers[1].type.id, "Exception")

    def test_deployment_snapshot_ownership_loss_bypasses_token_release(self):
        node = self.functions["build_and_deploy_software_bot"]
        handlers = [
            child for child in ast.walk(node)
            if isinstance(child, ast.ExceptHandler)
            and isinstance(child.type, ast.Name)
            and child.type.id == "OrderLeaseOwnershipLost"
        ]
        self.assertEqual(len(handlers), 4)
        for handler in handlers:
            source = ast.get_source_segment(self.source, handler)
            self.assertIn("raise", source)
            self.assertNotIn("release_generated_discord_token", source)
            self.assertNotIn("retry_discord_request", source)

    def test_database_startup_fails_closed_without_lease_schema(self):
        node = self.functions["initialize_database"]
        source = ast.get_source_segment(self.source, node)
        self.assertIn("lease_owner", source)
        self.assertIn("lease_generation", source)
        self.assertIn("lease_expires_at", source)
        self.assertIn("missing active-order lease columns", source)
        self.assertIn("2026-12-21-active-order-leases.sql", source)

    def test_startup_only_interrupts_orders_without_a_live_lease(self):
        node = self.functions["initialize_database"]
        sql_literals = [
            child.value for child in ast.walk(node)
            if isinstance(child, ast.Constant)
            and isinstance(child.value, str)
            and "UPDATE grox_orders" in child.value
        ]
        self.assertEqual(len(sql_literals), 1)
        sql = sql_literals[0].lower()
        self.assertIn("lease_owner = null", sql)
        self.assertIn("lease_expires_at = null", sql)
        self.assertIn("(lease_owner is null and lease_expires_at is null)", sql)
        self.assertIn("(lease_owner is not null and lease_expires_at <= now())", sql)
        self.assertNotIn("or lease_owner is null", sql)
        self.assertNotIn("or lease_expires_at is null", sql)
        self.assertIn("status in ('waiting_tz', 'in_progress')", sql)


if __name__ == "__main__":
    unittest.main()
