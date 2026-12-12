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

    def test_false_build_result_is_not_saved_without_a_reason_code(self):
        process_order = next(
            node for node in self.tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "process_order"
        )
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        source = ast.get_source_segment(source_path.read_text(encoding="utf-8"), process_order)
        self.assertIn('order.error_type = "BuildOrDeployReturnedFalse"', source)


if __name__ == "__main__":
    unittest.main()


    def test_order_tracks_render_creation_intent(self):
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
        self.assertIn("render_service_name", fields)
        self.assertIn("render_creation_state", fields)

    def test_render_intent_is_persisted_before_non_idempotent_create(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        source = source_path.read_text(encoding="utf-8")
        build = next(
            node for node in self.tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "build_and_deploy_software_bot"
        )
        body = ast.get_source_segment(source, build)
        intent_pos = body.index('order.render_creation_state = "REQUESTED"')
        save_pos = body.index("await save_order(order)", intent_pos)
        post_pos = body.index("await deploy_project_to_render(", intent_pos)
        self.assertLess(intent_pos, save_pos)
        self.assertLess(save_pos, post_pos)

    def test_ambiguous_render_outcome_is_persisted_as_uncertain(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        source = source_path.read_text(encoding="utf-8")
        build = next(
            node for node in self.tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "build_and_deploy_software_bot"
        )
        body = ast.get_source_segment(source, build)
        self.assertIn('"UNCERTAIN" if error.creation_uncertain else "FAILED"', body)
        self.assertIn('order.render_creation_state = "CREATED"', body)
