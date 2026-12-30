import ast
import asyncio
from pathlib import Path
import unittest


def load_retry_runner(namespace):
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "run_recovered_order_verification_with_retries"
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
    exec(compile(ast.fix_missing_locations(module), str(source_path), "exec"), namespace)
    return namespace[function.name]


class FakeAsyncio:
    CancelledError = asyncio.CancelledError

    def __init__(self):
        self.delays = []

    async def sleep(self, delay):
        self.delays.append(delay)


class RecoveredRenderOrderRetryTests(unittest.IsolatedAsyncioTestCase):
    def make_runner(self, results):
        fake_asyncio = FakeAsyncio()
        calls = []

        async def reconcile():
            return False

        async def verify():
            calls.append(True)
            result = results.pop(0)
            if isinstance(result, BaseException):
                raise result
            return result

        async def verify_github_publication():
            return False

        namespace = {
            "asyncio": fake_asyncio,
            "discord_ready": True,
            "db_pool": object(),
            "recover_uncertain_github_publications": verify_github_publication,
            "recover_interrupted_sandbox_checkpoints": reconcile,
            "RECOVERED_ORDER_VERIFY_MAX_ATTEMPTS": 3,
            "RECOVERED_ORDER_VERIFY_RETRY_DELAYS": (60, 300),
            "recover_unlinked_render_services": reconcile,
            "verify_recovered_render_orders": verify,
        }
        return load_retry_runner(namespace), calls, fake_asyncio

    async def test_stops_immediately_when_no_recovered_orders_remain(self):
        runner, calls, fake_asyncio = self.make_runner([False])

        await runner()

        self.assertEqual(len(calls), 1)
        self.assertEqual(fake_asyncio.delays, [])

    async def test_retries_pending_orders_with_bounded_backoff(self):
        runner, calls, fake_asyncio = self.make_runner([True, True, True])

        await runner()

        self.assertEqual(len(calls), 3)
        self.assertEqual(fake_asyncio.delays, [60, 300])

    async def test_unexpected_verification_exception_uses_bounded_retry(self):
        runner, calls, fake_asyncio = self.make_runner([
            RuntimeError("unexpected verification failure"),
            False,
        ])

        await runner()

        self.assertEqual(len(calls), 2)
        self.assertEqual(fake_asyncio.delays, [60])

    async def test_stops_when_second_pass_clears_queue(self):
        runner, calls, fake_asyncio = self.make_runner([True, False])

        await runner()

        self.assertEqual(len(calls), 2)
        self.assertEqual(fake_asyncio.delays, [60])

    async def test_does_not_retry_after_discord_or_database_readiness_lost(self):
        fake_asyncio = FakeAsyncio()
        calls = []

        async def reconcile():
            return False

        async def verify():
            calls.append(True)
            return True

        namespace = {
            "asyncio": fake_asyncio,
            "discord_ready": False,
            "db_pool": object(),
            "recover_uncertain_github_publications": reconcile,
            "recover_interrupted_sandbox_checkpoints": reconcile,
            "RECOVERED_ORDER_VERIFY_MAX_ATTEMPTS": 3,
            "RECOVERED_ORDER_VERIFY_RETRY_DELAYS": (60, 300),
            "recover_unlinked_render_services": reconcile,
            "verify_recovered_render_orders": verify,
        }
        runner = load_retry_runner(namespace)

        await runner()

        self.assertEqual(calls, [])
        self.assertEqual(fake_asyncio.delays, [])

    async def test_cancellation_propagates_without_further_retries(self):
        runner, calls, fake_asyncio = self.make_runner(
            [asyncio.CancelledError()]
        )

        with self.assertRaises(asyncio.CancelledError):
            await runner()

        self.assertEqual(len(calls), 1)
        self.assertEqual(fake_asyncio.delays, [])



class FakeTask:
    def __init__(self, cancelled=False):
        self._cancelled = cancelled

    def cancelled(self):
        return self._cancelled


def load_completion_callback(namespace):
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_on_recovered_order_verification_done"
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
    exec(compile(ast.fix_missing_locations(module), str(source_path), "exec"), namespace)
    return namespace[function.name]


class RecoveredRenderOrderSchedulerCallbackTests(unittest.TestCase):
    def make_callback(self, current_task, requested=True, cancelled=False):
        scheduled = []
        order_tasks = {current_task}
        namespace = {
            "asyncio": asyncio,
            "recovered_order_verification_task": current_task,
            "recovered_order_verification_requested": requested,
            "order_tasks": order_tasks,
            "discord_ready": True,
            "db_pool": object(),
            "schedule_recovered_order_verification": lambda: scheduled.append(True),
        }
        callback = load_completion_callback(namespace)
        return callback, namespace, scheduled, order_tasks

    def test_stale_completion_callback_cannot_consume_new_tasks_followup(self):
        old_task = FakeTask()
        new_task = FakeTask()
        callback, namespace, scheduled, order_tasks = self.make_callback(new_task)

        callback(old_task)

        self.assertIs(namespace["recovered_order_verification_task"], new_task)
        self.assertTrue(namespace["recovered_order_verification_requested"])
        self.assertEqual(scheduled, [])
        self.assertNotIn(old_task, order_tasks)

    def test_current_completion_callback_schedules_requested_followup(self):
        task = FakeTask()
        callback, namespace, scheduled, order_tasks = self.make_callback(task)

        callback(task)

        self.assertIsNone(namespace["recovered_order_verification_task"])
        self.assertFalse(namespace["recovered_order_verification_requested"])
        self.assertEqual(scheduled, [True])
        self.assertNotIn(task, order_tasks)

    def test_cancelled_completion_does_not_schedule_followup(self):
        task = FakeTask(cancelled=True)
        callback, namespace, scheduled, order_tasks = self.make_callback(task)

        callback(task)

        self.assertIsNone(namespace["recovered_order_verification_task"])
        self.assertFalse(namespace["recovered_order_verification_requested"])
        self.assertEqual(scheduled, [])
        self.assertNotIn(task, order_tasks)


class RecoveryReadinessWakeupTests(unittest.TestCase):
    def test_gateway_ready_handlers_request_followup_for_an_active_task(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))

        for handler_name in ("on_ready", "on_resumed"):
            handler = next(
                node for node in tree.body
                if isinstance(node, ast.AsyncFunctionDef)
                and node.name == handler_name
            )
            calls = [
                node for node in ast.walk(handler)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "schedule_recovered_order_verification"
            ]
            self.assertTrue(calls, f"{handler_name} must schedule recovery")
            self.assertTrue(
                any(
                    any(
                        keyword.arg == "force_followup"
                        and isinstance(keyword.value, ast.Constant)
                        and keyword.value.value is True
                        for keyword in call.keywords
                    )
                    for call in calls
                ),
                f"{handler_name} must request a follow-up when an old task is active",
            )


def load_recovery_scheduler(namespace):
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "schedule_recovered_order_verification"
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
    exec(compile(ast.fix_missing_locations(module), str(source_path), "exec"), namespace)
    return namespace[function.name]


class RecoverySchedulerFollowupTests(unittest.TestCase):
    def test_force_followup_is_retained_while_existing_task_is_running(self):
        class ActiveTask:
            def done(self):
                return False

        active_task = ActiveTask()
        namespace = {
            "recovered_order_verification_task": active_task,
            "recovered_order_verification_requested": False,
            "discord_ready": True,
            "db_pool": object(),
            "order_tasks": set(),
        }
        scheduler = load_recovery_scheduler(namespace)

        scheduler(force_followup=True)

        self.assertIs(namespace["recovered_order_verification_task"], active_task)
        self.assertTrue(namespace["recovered_order_verification_requested"])

    def test_non_forced_schedule_does_not_create_spurious_followup(self):
        class ActiveTask:
            def done(self):
                return False

        active_task = ActiveTask()
        namespace = {
            "recovered_order_verification_task": active_task,
            "recovered_order_verification_requested": False,
            "discord_ready": True,
            "db_pool": object(),
            "order_tasks": set(),
        }
        scheduler = load_recovery_scheduler(namespace)

        scheduler()

        self.assertIs(namespace["recovered_order_verification_task"], active_task)
        self.assertFalse(namespace["recovered_order_verification_requested"])


if __name__ == "__main__":
    unittest.main()
