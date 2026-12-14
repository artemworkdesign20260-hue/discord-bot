import ast
import unittest
from pathlib import Path
from types import SimpleNamespace

from order_recovery import mark_order_interrupted


class OrderInterruptionMetadataTests(unittest.TestCase):
    def test_records_previous_status_and_stage(self):
        order = SimpleNamespace(status="IN_PROGRESS", error_type=None, error_stage=None)

        self.assertTrue(mark_order_interrupted(order, "software_bot_build_and_deploy"))

        self.assertEqual(order.status, "INTERRUPTED")
        self.assertEqual(order.interrupted_from_status, "IN_PROGRESS")
        self.assertEqual(order.error_type, "ProcessInterrupted")
        self.assertEqual(order.error_stage, "software_bot_build_and_deploy")

    def test_records_waiting_stage_without_losing_previous_status(self):
        order = SimpleNamespace(status="WAITING_TZ")

        self.assertTrue(mark_order_interrupted(order, "wait_initial_task"))

        self.assertEqual(order.interrupted_from_status, "WAITING_TZ")
        self.assertEqual(order.status, "INTERRUPTED")

    def test_does_not_rewrite_terminal_order(self):
        for status in ("COMPLETED", "ERROR", "EXPIRED", "CANCELLED", "QA_FAILED", "UNSUPPORTED", "INTERRUPTED"):
            order = SimpleNamespace(status=status)
            self.assertFalse(mark_order_interrupted(order, "shutdown"))
            self.assertEqual(order.status, status)
            self.assertFalse(hasattr(order, "interrupted_from_status"))

    def test_bounds_stage_metadata(self):
        order = SimpleNamespace(status="IN_PROGRESS")
        self.assertTrue(mark_order_interrupted(order, "x" * 200))
        self.assertEqual(len(order.error_stage), 120)

    def test_prefers_durable_processing_stage_over_generic_task_stage(self):
        order = SimpleNamespace(
            status="IN_PROGRESS",
            processing_stage="render_create",
        )

        self.assertTrue(mark_order_interrupted(order, "software_bot_build_and_deploy"))

        self.assertEqual(order.error_stage, "render_create")
        self.assertEqual(order.processing_stage, "render_create")



class StartupRecoveryPersistenceTests(unittest.TestCase):
    def test_hard_restart_uses_durable_processing_stage(self):
        source = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        initialize = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "initialize_database"
        )
        sql = "\\n".join(
            node.value
            for node in ast.walk(initialize)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and "UPDATE grox_orders" in node.value
        )
        self.assertIn("payload->>'processing_stage'", sql)
        self.assertIn("'process_restart'", sql)
        self.assertIn("NULLIF(payload->>'processing_stage', '')", sql)
        self.assertIn("interrupted_from_status", sql)



    def test_startup_releases_only_reservations_from_pre_render_stages(self):
        source = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        initialize = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "initialize_database"
        )
        cleanup_sql = next(
            node.value
            for node in ast.walk(initialize)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and "DELETE FROM grox_discord_token_reservations" in node.value
        )
        self.assertIn("orders.status = 'INTERRUPTED'", cleanup_sql)
        self.assertIn("orders.payload->>'error_type' = 'ProcessInterrupted'", cleanup_sql)
        for stage in (
            "token_reserving",
            "token_reserved",
            "github_publish",
            "github_published",
        ):
            self.assertIn(f"'{stage}'", cleanup_sql)
        self.assertNotIn("'render_create'", cleanup_sql)
        self.assertNotIn("'render_created'", cleanup_sql)

    def test_token_reservation_has_durable_pre_and_post_insert_checkpoints(self):
        source = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        build = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "build_and_deploy_software_bot"
        )
        reserve = next(
            node for node in ast.walk(build)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "reserve_generated_discord_token"
        )
        stages = [
            node for node in ast.walk(build)
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == "order"
                and target.attr == "processing_stage"
                for target in node.targets
            )
            and isinstance(node.value, ast.Constant)
        ]
        before = [
            node for node in stages
            if node.value.value == "token_reserving"
        ]
        after = [
            node for node in stages
            if node.value.value == "token_reserved"
        ]
        self.assertEqual(len(before), 1)
        self.assertEqual(len(after), 1)
        self.assertLess(before[0].lineno, reserve.lineno)
        self.assertGreater(after[0].lineno, reserve.lineno)



    def test_thread_creation_is_checkpointed_before_and_after_discord_call(self):
        source = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        process = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "process_order"
        )
        create_call = next(
            node for node in ast.walk(process)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "create_order_thread_with_retry"
        )
        stages = [
            node for node in ast.walk(process)
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == "order"
                and target.attr == "processing_stage"
                for target in node.targets
            )
            and isinstance(node.value, ast.Constant)
        ]
        before = next(node for node in stages if node.value.value == "thread_create")
        after = next(node for node in stages if node.value.value == "thread_created")
        self.assertLess(before.lineno, create_call.lineno)
        self.assertGreater(after.lineno, create_call.lineno)

    def test_ambiguous_thread_creation_marks_order_interrupted(self):
        source = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        process = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "process_order"
        )
        handler = next(
            handler for node in ast.walk(process)
            if isinstance(node, ast.Try)
            for handler in node.handlers
            if isinstance(handler.type, ast.Name)
            and handler.type.id == "ThreadCreationUncertainError"
        )
        assignments = {
            target.attr: node.value
            for node in handler.body
            if isinstance(node, ast.Assign)
            for target in node.targets
            if isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and target.value.id == "order"
        }
        self.assertEqual(assignments["status"].value, "INTERRUPTED")
        self.assertEqual(assignments["processing_stage"].value, "thread_create_uncertain")
        self.assertIsInstance(assignments["error_stage"], ast.Name)
        self.assertEqual(assignments["error_stage"].id, "current_stage")



if __name__ == "__main__":
    unittest.main()
