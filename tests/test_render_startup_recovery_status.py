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
        self.assertTrue(any("WHERE o.status = 'INTERRUPTED'" in query for query in sql))

    def test_image_recovery_requires_environment_fingerprint_and_checks_it_atomically(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        source = source_path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "recover_unlinked_render_services"
        )
        function_source = ast.get_source_segment(source, function)

        self.assertIn("render_environment_fingerprints_from_order(", function_source)
        self.assertIn("expected_env_fingerprints=expected_env_fingerprints", function_source)
        self.assertIn("expected_request_fingerprint", function_source)
        self.assertIn("row[\"request_fingerprint\"] != expected_request_fingerprint", function_source)
        self.assertIn("payload->'render_environment_fingerprints' = $9::jsonb", function_source)
        self.assertIn("container_image_digest", function_source)
        self.assertIn("identity.get(\"image_digest\")", function_source)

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
            self.assertIn("AND o.order_id > $1", query)
            self.assertIn("ORDER BY o.order_id ASC", query)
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


    def test_recovered_order_verification_paginates_past_unresolved_first_page(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        source = source_path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "verify_recovered_render_orders"
        )
        queries = [
            node.value
            for node in ast.walk(function)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and "FROM grox_orders AS o" in node.value
        ]

        self.assertEqual(len(queries), 2)
        for query in queries:
            self.assertIn("WHERE o.status = 'DEPLOYMENT_RECOVERED'", query)
            self.assertIn("AND o.order_id > $1", query)
            self.assertIn("ORDER BY o.order_id ASC", query)
            self.assertIn("LIMIT 100", query)

        function_source = ast.get_source_segment(source, function)
        self.assertIn("while rows:", function_source)
        self.assertIn('last_order_id = rows[-1]["order_id"]', function_source)
        self.assertIn("checked_count += len(rows)", function_source)
        self.assertIn("return checked_count > 0", function_source)

    def test_recovered_order_completion_uses_order_lease_and_operation_ledger(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        source = source_path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "verify_recovered_render_orders"
        )
        function_source = ast.get_source_segment(source, function)

        self.assertIn("OrderLeaseContext.claim_recovered(", function_source)
        self.assertNotIn("prepare_order_for_resume(", function_source)
        self.assertIn("OrderLeaseWriter(lease_context)", function_source)
        self.assertIn("send_order_completion_notice(", function_source)
        self.assertIn("async def submit_completion_notice", function_source)
        self.assertNotIn("UPDATE grox_orders", function_source)
        self.assertIn("lease_writer.save(order)", function_source)

    def test_recovered_completion_notice_must_succeed_before_terminal_status(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        source = source_path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "verify_recovered_render_orders"
        )
        function_source = ast.get_source_segment(source, function)

        send_at = function_source.index("await send_order_completion_notice(")
        completion_at = function_source.index('order.status = "COMPLETED"', send_at)
        finalize_at = function_source.index("await lease_writer.save(order)", completion_at)
        self.assertLess(send_at, completion_at)
        self.assertLess(completion_at, finalize_at)
        self.assertIn("completed_message(order)", function_source)
        self.assertIn("history_limit=None", function_source)
        self.assertIn("reconcile_planned=True", function_source)
        self.assertIn("channel.history(limit=history_limit)", (source_path.parent / "discord_completion_runtime.py").read_text(encoding="utf-8"))
        runtime_source = (source_path.parent / "discord_completion_runtime.py").read_text(encoding="utf-8")
        self.assertIn('"enforce_nonce": True', runtime_source)
        self.assertNotIn(
            "await notify_order_progress(thread, completed_message(order))",
            function_source,
        )


    def test_recovery_update_compares_all_persisted_render_identity_fields(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        source = source_path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "recover_unlinked_render_services"
        )
        updates = [
            node.value
            for node in ast.walk(function)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and "UPDATE grox_orders" in node.value
        ]

        self.assertEqual(len(updates), 1)
        query = updates[0]
        self.assertIn("AND COALESCE(payload->>'render_service_name', '') = $4", query)
        self.assertIn("AND COALESCE(payload->>'project_repo_path', '') = $5", query)
        self.assertIn("AND COALESCE(payload->>'project_branch', '') = $6", query)
        self.assertIn("container_image_ref", query)
        self.assertIn("render_registry_credential_id", query)

        execute_calls = [
            node for node in ast.walk(function)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "execute"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and "UPDATE grox_orders" in node.args[0].value
        ]
        self.assertEqual(len(execute_calls), 1)
        arguments = execute_calls[0].args[1:]
        self.assertEqual(len(arguments), 10)
        self.assertEqual(
            [ast.unparse(argument) for argument in arguments[3:6]],
            [
                "identity['service_name']",
                "identity['root_dir']",
                "identity['branch']",
            ],
        )
        self.assertEqual(
            [ast.unparse(argument) for argument in arguments[8:10]],
            [
                "json.dumps(payload.get('render_environment_fingerprints')) if identity.get('image_ref') else None",
                "identity.get('image_digest')",
            ],
        )


if __name__ == "__main__":
    unittest.main()
