import unittest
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



if __name__ == "__main__":
    unittest.main()
