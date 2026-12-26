import ast
from pathlib import Path
import unittest


class OrderErrorMetadataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        cls.tree = ast.parse(source_path.read_text(encoding="utf-8"))

    def test_order_dataclass_persists_safe_error_fields(self):
        order = next(
            node for node in self.tree.body
            if isinstance(node, ast.ClassDef) and node.name == "Order"
        )
        fields = {
            target.id
            for node in order.body
            if isinstance(node, ast.AnnAssign)
            for target in [node.target]
            if isinstance(target, ast.Name)
        }
        self.assertIn("error_type", fields)
        self.assertIn("error_stage", fields)

    def test_order_processing_records_exception_type_and_stage(self):
        process_order = next(
            node for node in self.tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "process_order"
        )
        source = ast.get_source_segment(
            Path(__file__).resolve().parents[1].joinpath("main.py").read_text(encoding="utf-8"),
            process_order,
        )
        self.assertIn('order.error_type = type(error).__name__', source)
        self.assertIn('order.error_stage = current_stage', source)
        self.assertIn('current_stage = "software_bot_build_and_deploy"', source)

    def test_every_error_transition_records_type_and_stage(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        source = source_path.read_text(encoding="utf-8")
        process_order = next(
            node for node in self.tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "process_order"
        )
        body = ast.get_source_segment(source, process_order)
        error_transitions = body.count('order.status = "ERROR"')
        self.assertGreater(error_transitions, 0)
        # Some recoverable failures record their exception metadata before
        # the worker decides whether the order can become terminal. Require
        # coverage for every ERROR transition without assuming a 1:1 count.
        self.assertGreaterEqual(body.count("order.error_type ="), error_transitions + 1)
        self.assertGreaterEqual(body.count("order.error_stage ="), error_transitions)

    def test_unsupported_platform_is_not_mislabeled_as_runtime_error(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        source = source_path.read_text(encoding="utf-8")
        process_order = next(
            node for node in self.tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "process_order"
        )
        body = ast.get_source_segment(source, process_order)
        self.assertIn('if detect_bot_platform(order.task) != "Discord":', body)
        self.assertIn('order.status = "UNSUPPORTED"', body)

    def test_startup_recovery_rechecks_interrupted_orders_with_saved_render_ids(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        source = source_path.read_text(encoding="utf-8")
        self.assertIn("status = 'INTERRUPTED'", source)
        self.assertIn("persisted_service_id != recovered_service_id", source)
        self.assertIn("payload->>'render_service_id' = $3", source)
        self.assertIn("render_recovery_payload_updates(", source)

    def test_startup_recovery_does_not_downgrade_completed_orders(self):
        recovery = next(
            node for node in self.tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "recover_unlinked_render_services"
        )
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        body = ast.get_source_segment(
            source_path.read_text(encoding="utf-8"),
            recovery,
        )
        self.assertIn("WHERE o.status = 'INTERRUPTED'", body)
        self.assertIn("AND status = 'INTERRUPTED'", body)

    def test_project_pipeline_has_distinct_failure_stages(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        source = source_path.read_text(encoding="utf-8")
        for stage in (
            "project_generation",
            "github_publish_outcome_unknown",
            "github_publish_reconciliation_required",
            "github_publish_intent",
            "github_publish_verification",
            "render_create",
            "render_create_outcome_unknown",
            "render_create_reconciliation_required",
            "render_create_operation_intent",
            "render_readiness",
            "persist_render_identity",
        ):
            with self.subTest(stage=stage):
                self.assertIn(f'order.error_stage = "{stage}"', source)

    def test_outer_error_handler_preserves_specific_pipeline_stage(self):
        process_order = next(
            node for node in self.tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "process_order"
        )
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        source = ast.get_source_segment(source_path.read_text(encoding="utf-8"), process_order)
        self.assertIn("order.error_stage = order.error_stage or current_stage", source)
        self.assertIn("order.error_type = order.error_type or type(error).__name__", source)

    def test_stale_order_snapshot_cannot_overwrite_recovery_or_terminal_state(self):
        save_order = next(
            node for node in self.tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "save_order"
        )
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        body = ast.get_source_segment(
            source_path.read_text(encoding="utf-8"),
            save_order,
        )
        # save_order delegates SQL to the production persistence adapter.
        adapter_path = Path(__file__).resolve().parents[1] / "order_snapshot_persistence.py"
        adapter_source = adapter_path.read_text(encoding="utf-8")
        self.assertIn("ON CONFLICT (order_id) DO UPDATE SET", adapter_source)
        self.assertIn("WHERE grox_orders.status NOT IN", adapter_source)
        for protected_status in (
            "INTERRUPTED",
            "DEPLOYMENT_RECOVERED",
            "COMPLETED",
            "ERROR",
            "EXPIRED",
            "CANCELLED",
            "QA_FAILED",
            "UNSUPPORTED",
        ):
            with self.subTest(status=protected_status):
                self.assertIn(f"'{protected_status}'", adapter_source)


    def test_provider_side_effect_identity_snapshots_fail_closed(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        source = source_path.read_text(encoding="utf-8")
        required_stages = (
            "persist_project_identity",
            "persist_published_commit",
            "persist_render_service_name",
            "persist_render_identity",
        )
        start = source.index("async def build_and_deploy_software_bot(")
        end = source.index("async def create_order_thread_with_retry(", start)
        deployment = source[start:end]
        self.assertEqual(deployment.count("await order_writer.save(order)"), 18)
        self.assertNotIn("require_order_snapshot_saved(await order_writer.save(order))", deployment)
        for stage in required_stages:
            with self.subTest(stage=stage):
                self.assertIn(f'order.error_stage = "{stage}"', source)

    def test_false_build_result_is_not_saved_without_a_reason_code(self):
        process_order = next(
            node for node in self.tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "process_order"
        )
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        source = ast.get_source_segment(source_path.read_text(encoding="utf-8"), process_order)
        self.assertIn('order.error_type = order.error_type or "BuildOrDeployReturnedFalse"', source)
        self.assertIn('order.error_stage = order.error_stage or current_stage', source)


if __name__ == "__main__":
    unittest.main()
