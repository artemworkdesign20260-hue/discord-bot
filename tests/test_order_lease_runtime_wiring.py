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

    def test_ownership_loss_skips_notifications_and_finally_writes(self):
        node = self.functions["process_order"]
        handlers = [
            child for child in ast.walk(node)
            if isinstance(child, ast.ExceptHandler)
            and isinstance(child.type, ast.Name)
            and child.type.id == "OrderLeaseOwnershipLost"
            and any(
                isinstance(statement, ast.Assign)
                and any(
                    isinstance(target, ast.Name)
                    and target.id == "lease_ownership_lost"
                    for target in statement.targets
                )
                for statement in child.body
            )
        ]
        self.assertGreaterEqual(len(handlers), 1)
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
        deployment_tries = [
            child for child in ast.walk(node)
            if isinstance(child, ast.Try)
            and any(
                isinstance(descendant, ast.Call)
                and isinstance(descendant.func, ast.Name)
                and descendant.func.id == "build_and_deploy_software_bot"
                for statement in child.body
                for descendant in ast.walk(statement)
            )
        ]
        self.assertTrue(deployment_tries)
        deployment_try = min(
            deployment_tries,
            key=lambda child: child.end_lineno - child.lineno,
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

    def test_token_reservation_release_uses_transactional_lease_fence(self):
        node = self.functions["release_generated_discord_token"]
        source = ast.get_source_segment(self.source, node)
        self.assertIn("release_discord_token_under_lease", source)
        self.assertIn("lease_context=lease_context", source)
        helper_path = Path(__file__).resolve().parents[1] / "discord_token_reservations.py"
        helper = helper_path.read_text(encoding="utf-8").lower()
        self.assertIn("for update", helper)
        self.assertIn("lease_expires_at > clock_timestamp()", helper)
        self.assertIn("async with connection.transaction()", helper)

    def test_startup_fails_closed_without_complete_operation_ledger(self):
        node = self.functions["initialize_database"]
        source = ast.get_source_segment(self.source, node).lower()
        for table in (
            "grox_order_operations",
            "grox_order_operation_attempts",
            "grox_order_operation_observations",
        ):
            self.assertIn(table, source)
        for trigger in (
            "grox_order_operations_record_attempt",
            "grox_order_operation_observations_guard_insert",
            "grox_order_operation_observations_commit_guard",
            "grox_order_operation_observations_no_update",
            "grox_order_operations_immutable_update",
            "grox_order_operations_no_delete",
            "grox_order_operation_attempts_no_update",
        ):
            self.assertIn(trigger, source)
        self.assertIn("has_table_privilege", source)
        self.assertIn("2026-12-22-order-operation-ledger.sql", source)
        self.assertIn("operation-ledger triggers are missing, disabled, or wired to the wrong function", source)
        self.assertIn("trigger.tgenabled in ('o', 'a')", source)

    def test_startup_recovery_preserves_orders_with_unresolved_provider_operations(self):
        node = self.functions["initialize_database"]
        sql_literals = [
            ast.literal_eval(value)
            for value in ast.walk(node)
            if isinstance(value, ast.Constant)
            and isinstance(value.value, str)
            and "UPDATE grox_orders" in value.value
        ]
        sql = "\n".join(sql_literals).lower()
        self.assertIn("not exists", sql)
        self.assertIn("public.grox_order_operations", sql)
        self.assertIn("'submission_possible'", sql)
        self.assertIn("'outcome_unknown'", sql)

    def test_runtime_distinguishes_unresolved_finalization_from_lease_loss(self):
        node = self.functions["process_order"]
        source = ast.get_source_segment(self.source, node)
        blocked = source.rindex("except OrderFinalizationBlocked")
        lost = source.rindex("except OrderLeaseOwnershipLost")
        self.assertLess(blocked, lost)
        self.assertIn("[ORDER FINALIZATION BLOCKED]", source)
        self.assertIn("finalization_blocked = True", source[blocked:lost])
        self.assertIn("not finalization_blocked", source)

    def test_error_notification_waits_for_confirmed_terminal_persistence(self):
        node = self.functions["process_order"]
        handlers = [
            child for child in ast.walk(node)
            if isinstance(child, ast.ExceptHandler)
            and isinstance(child.type, ast.Name)
            and child.type.id == "Exception"
            and any(
                isinstance(descendant, ast.Call)
                and isinstance(descendant.func, ast.Name)
                and descendant.func.id == "safe_error_detail"
                for statement in child.body
                for descendant in ast.walk(statement)
            )
        ]
        self.assertGreaterEqual(len(handlers), 1)
        source = ast.get_source_segment(self.source, handlers[0])
        self.assertIn("can_notify_error = order_writer is None and lease_context is None", source)
        self.assertIn("await order_writer.save(order)", source)
        self.assertIn('can_notify_error = order.status == "ERROR"', source)
        self.assertIn("except OrderFinalizationBlocked", source)
        self.assertIn("except OrderLeaseOwnershipLost", source)
        self.assertIn("if can_notify_error:", source)
        self.assertLess(
            source.index("await order_writer.save(order)"),
            source.index("await retry_discord_request(message.channel.send"),
        )
        self.assertIn("failure notification suppressed", source)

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
        self.assertIn("lease_owner is not null", sql)
        self.assertIn("lease_generation >= 1", sql)
        self.assertIn("lease_expires_at is not null", sql)
        self.assertIn("lease_expires_at <= clock_timestamp()", sql)
        self.assertNotIn("lease_owner is null", sql)
        self.assertNotIn("lease_expires_at is null", sql)
        self.assertIn("status in ('waiting_tz', 'in_progress')", sql)


    def test_token_reservation_requires_and_passes_the_live_lease_context(self):
        node = self.functions["reserve_generated_discord_token"]
        args = {arg.arg for arg in node.args.args}
        self.assertIn("lease_context", args)
        source = ast.get_source_segment(self.source, node)
        self.assertIn("reserve_discord_token_under_lease", source)
        self.assertIn("lease_context=lease_context", source)

        deployment = self.functions["build_and_deploy_software_bot"]
        calls = [
            child for child in ast.walk(deployment)
            if isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id == "reserve_generated_discord_token"
        ]
        self.assertEqual(len(calls), 1)
        self.assertTrue(
            any(
                keyword.arg == "lease_context"
                and isinstance(keyword.value, ast.Attribute)
                and keyword.value.attr == "lease_context"
                for keyword in calls[0].keywords
            )
            or (
                len(calls[0].args) >= 4
                and isinstance(calls[0].args[3], ast.Attribute)
                and calls[0].args[3].attr == "lease_context"
            )
        )

if __name__ == "__main__":
    unittest.main()
