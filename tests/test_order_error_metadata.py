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
        self.assertIn('order.error_type = order.error_type or type(error).__name__', source)
        self.assertIn('order.error_stage = order.error_stage or current_stage', source)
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
        self.assertEqual(body.count("order.error_type ="), error_transitions)
        self.assertEqual(body.count("order.error_stage ="), error_transitions)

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

    def test_startup_recovery_only_targets_interrupted_or_uncertain_render_creates(self):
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
        self.assertIn("status = 'INTERRUPTED'", body)
        self.assertIn("status = 'ERROR'", body)
        self.assertIn("payload->>'error_stage' = 'render_create'", body)
        self.assertIn("payload->>'render_creation_uncertain' = 'true'", body)
        self.assertNotIn("status = 'COMPLETED'", body)

    def test_project_pipeline_has_distinct_failure_stages(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        source = source_path.read_text(encoding="utf-8")
        for stage in (
            "project_generation",
            "github_publish",
            "render_create",
            "render_readiness",
            "persist_render_identity",
        ):
            with self.subTest(stage=stage):
                self.assertIn(f'order.error_stage = "{stage}"', source)

    def test_inner_build_error_handler_preserves_specific_render_stage(self):
        process_order = next(
            node for node in self.tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "process_order"
        )
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        source = ast.get_source_segment(source_path.read_text(encoding="utf-8"), process_order)
        self.assertIn("order.error_stage = order.error_stage or current_stage", source)
        self.assertIn("order.render_creation_uncertain", source_path.read_text(encoding="utf-8"))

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
