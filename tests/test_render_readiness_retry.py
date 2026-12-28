import ast
from pathlib import Path
import unittest
from types import SimpleNamespace


def load_transition():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "mark_render_readiness_pending"
    )
    module = ast.Module(
        body=[
            ast.ImportFrom(
                module="__future__",
                names=[ast.alias(name="annotations")],
                level=0,
            ),
            function,
        ],
        type_ignores=[],
    )
    namespace = {}
    exec(compile(ast.fix_missing_locations(module), str(source_path), "exec"), namespace)
    return namespace[function.name]


class RenderReadinessRetryStateTests(unittest.TestCase):
    def test_pending_order_is_saved_before_retry_is_scheduled(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "persist_render_readiness_retry"
        )
        namespace = {"mark_render_readiness_pending": lambda order: setattr(order, "status", "DEPLOYMENT_RECOVERED")}
        events = []

        async def save_order(order):
            events.append(("save", order.status))

        def schedule(*, force_followup=False):
            events.append(("schedule", force_followup))

        namespace.update({"save_order": save_order, "schedule_recovered_order_verification": schedule})
        module = ast.Module(
            body=[
                ast.ImportFrom(
                    module="__future__",
                    names=[ast.alias(name="annotations")],
                    level=0,
                ),
                function,
            ],
            type_ignores=[],
        )
        exec(compile(ast.fix_missing_locations(module), str(source_path), "exec"), namespace)
        order = SimpleNamespace(status="IN_PROGRESS")
        import asyncio
        asyncio.run(namespace[function.name](order))

        self.assertEqual(events, [("save", "DEPLOYMENT_RECOVERED"), ("schedule", True)])

    def test_retry_backoff_matches_bounded_attempt_count(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        values = {}
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in {
                        "RECOVERED_ORDER_VERIFY_MAX_ATTEMPTS",
                        "RECOVERED_ORDER_VERIFY_RETRY_DELAYS",
                    }:
                        values[target.id] = ast.literal_eval(node.value)

        self.assertEqual(
            values["RECOVERED_ORDER_VERIFY_MAX_ATTEMPTS"],
            len(values["RECOVERED_ORDER_VERIFY_RETRY_DELAYS"]) + 1,
        )
        self.assertEqual(
            values["RECOVERED_ORDER_VERIFY_RETRY_DELAYS"],
            tuple(sorted(values["RECOVERED_ORDER_VERIFY_RETRY_DELAYS"])),
        )

    def test_request_during_active_retry_is_scheduled_after_current_pass(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "_on_recovered_order_verification_done"
        )
        events = []
        namespace = {
            "order_tasks": set(),
            "recovered_order_verification_requested": True,
            "discord_ready": True,
            "db_pool": object(),
            "schedule_recovered_order_verification": lambda: events.append("scheduled"),
        }
        module = ast.Module(
            body=[
                ast.ImportFrom(
                    module="__future__",
                    names=[ast.alias(name="annotations")],
                    level=0,
                ),
                function,
            ],
            type_ignores=[],
        )
        exec(compile(ast.fix_missing_locations(module), str(source_path), "exec"), namespace)
        task = object()
        namespace["order_tasks"].add(task)

        namespace[function.name](task)

        self.assertNotIn(task, namespace["order_tasks"])
        self.assertFalse(namespace["recovered_order_verification_requested"])
        self.assertEqual(events, ["scheduled"])

    def test_failed_build_result_persists_terminal_order_state(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        process_order = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "process_order"
        )
        failure_branch = next(
            node for node in ast.walk(process_order)
            if isinstance(node, ast.If)
            and isinstance(node.test, ast.UnaryOp)
            and isinstance(node.test.op, ast.Not)
            and isinstance(node.test.operand, ast.Name)
            and node.test.operand.id == "success"
        )
        save_calls = [
            node for node in ast.walk(failure_branch)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "save_order"
        ]
        self.assertTrue(
            save_calls,
            "Build failures must not remain only in the in-memory Order object.",
        )

    def test_regular_discord_readiness_failure_is_persisted_for_retry(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "build_and_deploy_software_bot"
        )
        retry_calls = [
            node for node in ast.walk(function)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "persist_render_readiness_retry"
        ]
        self.assertEqual(
            len(retry_calls),
            2,
            "Both Bot 2 and ordinary Discord bots must persist readiness failures.",
        )

    def test_readiness_timeout_keeps_created_service_retryable(self):
        mark_pending = load_transition()
        order = SimpleNamespace(
            status="IN_PROGRESS",
            error_type=None,
            error_stage=None,
            render_service_id="srv_existing_123",
            deployment_url="https://existing.onrender.com",
        )

        mark_pending(order)

        self.assertEqual(order.status, "DEPLOYMENT_RECOVERED")
        self.assertEqual(order.error_type, "RenderReadinessFailed")
        self.assertEqual(order.error_stage, "render_readiness")
        self.assertEqual(order.render_service_id, "srv_existing_123")
        self.assertEqual(order.deployment_url, "https://existing.onrender.com")

    def test_repeated_transition_does_not_change_service_identity(self):
        mark_pending = load_transition()
        order = SimpleNamespace(
            status="DEPLOYMENT_RECOVERED",
            error_type="RenderReadinessFailed",
            error_stage="render_readiness",
            render_service_id="srv_existing_456",
            deployment_url="https://same-service.onrender.com",
        )

        mark_pending(order)

        self.assertEqual(order.render_service_id, "srv_existing_456")
        self.assertEqual(order.deployment_url, "https://same-service.onrender.com")
        self.assertEqual(order.status, "DEPLOYMENT_RECOVERED")


if __name__ == "__main__":
    unittest.main()
