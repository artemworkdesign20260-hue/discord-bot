import ast
import asyncio
from pathlib import Path
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace


def load_cancel_order_tasks():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "cancel_order_tasks"
    )
    module = ast.fix_missing_locations(
        ast.Module(body=[function], type_ignores=[])
    )
    namespace = {"asyncio": asyncio, "order_tasks": set(), "shutdown_requested": False}
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace


def load_cleanup_runtime_resources(cancel_order_tasks, bot, health_runner, close_database, wait_for_detached_renewals=None):
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "cleanup_runtime_resources"
    )
    module = ast.fix_missing_locations(ast.Module(body=[function], type_ignores=[]))
    async def no_detached_renewals(timeout_seconds):
        return True

    namespace = {
        "asyncio": asyncio,
        "cancel_order_tasks": cancel_order_tasks,
        "bot": bot,
        "health_runner": health_runner,
        "close_database": close_database,
        "wait_for_detached_renewals": wait_for_detached_renewals or no_detached_renewals,
    }
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["cleanup_runtime_resources"]



def load_resume_order_command(namespace):
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "resume_order_command"
    )
    # The original function has an app_commands.describe decorator; the
    # extracted runtime harness must execute the undecorated callback.
    function.decorator_list = []
    module = ast.fix_missing_locations(
        ast.Module(body=[function], type_ignores=[])
    )
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["resume_order_command"]


def load_start_health_server(web, port):
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "start_health_server"
    )
    module = ast.fix_missing_locations(ast.Module(body=[function], type_ignores=[]))
    namespace = {"web": web, "PORT": port, "health_handler": object(), "readiness_handler": object()}
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["start_health_server"]


class OrderTaskShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def test_health_server_start_failure_cleans_partially_started_runner(self):
        calls = []

        class FakeApp:
            class Router:
                def add_get(self, *args):
                    calls.append(("route", args[0]))

            router = Router()

        class FakeRunner:
            def __init__(self, app):
                self.app = app

            async def setup(self):
                calls.append("setup")

            async def cleanup(self):
                calls.append("cleanup")

        class FakeSite:
            def __init__(self, runner, host, port):
                calls.append(("site", host, port))

            async def start(self):
                calls.append("start")
                raise OSError("port unavailable")

        fake_web = type("Web", (), {
            "Application": FakeApp,
            "AppRunner": FakeRunner,
            "TCPSite": FakeSite,
        })
        start = load_start_health_server(fake_web, 8080)
        with self.assertRaisesRegex(OSError, "port unavailable"):
            await start()
        self.assertIn("setup", calls)
        self.assertIn("start", calls)
        self.assertEqual(calls.count("cleanup"), 1)

    async def test_health_server_setup_failure_still_attempts_runner_cleanup(self):
        calls = []

        class FakeApp:
            class Router:
                def add_get(self, *args):
                    calls.append(("route", args[0]))

            router = Router()

        class FakeRunner:
            def __init__(self, app):
                self.app = app

            async def setup(self):
                calls.append("setup")
                raise RuntimeError("runner setup failed")

            async def cleanup(self):
                calls.append("cleanup")

        class FakeSite:
            def __init__(self, *args):
                self.args = args

            async def start(self):
                calls.append("start")

        fake_web = type("Web", (), {
            "Application": FakeApp,
            "AppRunner": FakeRunner,
            "TCPSite": FakeSite,
        })
        start = load_start_health_server(fake_web, 8080)
        with self.assertRaisesRegex(RuntimeError, "runner setup failed"):
            await start()
        self.assertIn("cleanup", calls)
        self.assertNotIn("start", calls)

    async def test_cleanup_attempts_later_stages_when_an_earlier_stage_fails(self):
        for failing_stage in ("orders", "bot", "health"):
            with self.subTest(failing_stage=failing_stage):
                calls = []

                async def cancel_orders():
                    calls.append("orders")
                    if failing_stage == "orders":
                        raise RuntimeError("orders cleanup failed")

                class FakeBot:
                    def is_closed(self):
                        return False

                    async def close(self):
                        calls.append("bot")
                        if failing_stage == "bot":
                            raise RuntimeError("bot close failed")

                class FakeHealthRunner:
                    async def cleanup(self):
                        calls.append("health")
                        if failing_stage == "health":
                            raise RuntimeError("health cleanup failed")

                async def close_database():
                    calls.append("database")

                cleanup = load_cleanup_runtime_resources(
                    cancel_orders, FakeBot(), FakeHealthRunner(), close_database
                )
                with self.assertRaisesRegex(RuntimeError, {
                    "orders": "orders cleanup failed",
                    "bot": "bot close failed",
                    "health": "health cleanup failed",
                }[failing_stage]):
                    await cleanup(None, FakeHealthRunner())

                expected = {
                    "orders": ["orders", "bot", "health"],
                    "bot": ["orders", "bot", "health", "database"],
                    "health": ["orders", "bot", "health", "database"],
                }[failing_stage]
                self.assertEqual(calls, expected)

    async def test_cleanup_awaits_signal_close_task_before_fallback_and_resources(self):
        calls = []

        async def cancel_orders():
            calls.append("orders")

        class FakeBot:
            def is_closed(self):
                return False

            async def close(self):
                calls.append("bot-fallback")

        class FakeHealthRunner:
            async def cleanup(self):
                calls.append("health")

        async def close_database():
            calls.append("database")

        async def signal_close():
            await asyncio.sleep(0)
            calls.append("signal-close")

        close_task = asyncio.create_task(signal_close())
        cleanup = load_cleanup_runtime_resources(
            cancel_orders, FakeBot(), FakeHealthRunner(), close_database
        )
        await cleanup(close_task, FakeHealthRunner())
        self.assertEqual(
            calls,
            ["orders", "signal-close", "bot-fallback", "health", "database"],
        )

    async def test_cleanup_leaves_database_open_when_detached_renewal_does_not_drain(self):
        calls = []

        async def cancel_orders():
            calls.append("orders")

        async def detached_renewals(timeout_seconds):
            calls.append(("renewal-barrier", timeout_seconds))
            return False

        class FakeBot:
            def is_closed(self):
                return True

        class FakeHealthRunner:
            async def cleanup(self):
                calls.append("health")

        async def close_database():
            calls.append("database")

        cleanup = load_cleanup_runtime_resources(
            cancel_orders, FakeBot(), FakeHealthRunner(), close_database,
            wait_for_detached_renewals=detached_renewals,
        )
        await cleanup(None, FakeHealthRunner())
        self.assertEqual(calls, ["orders", "health", ("renewal-barrier", 5.0)])

    async def test_cancelled_worker_drain_never_closes_database(self):
        drain_started = asyncio.Event()
        allow_drain_exit = asyncio.Event()
        calls = []

        async def cancel_orders():
            drain_started.set()
            await allow_drain_exit.wait()

        class FakeBot:
            def is_closed(self):
                return True

        class FakeHealthRunner:
            async def cleanup(self):
                calls.append("health")

        async def close_database():
            calls.append("database")

        cleanup = load_cleanup_runtime_resources(
            cancel_orders, FakeBot(), FakeHealthRunner(), close_database
        )
        task = asyncio.create_task(cleanup(None, FakeHealthRunner()))
        await asyncio.wait_for(drain_started.wait(), timeout=1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(calls, ["health"])
        allow_drain_exit.set()

    async def test_repeated_cleanup_cancellation_never_closes_database(self):
        drain_started = asyncio.Event()
        health_started = asyncio.Event()
        hold_health_cleanup = asyncio.Event()
        calls = []

        async def cancel_orders():
            drain_started.set()
            await asyncio.Event().wait()

        class FakeBot:
            def is_closed(self):
                return True

        class FakeHealthRunner:
            async def cleanup(self):
                calls.append("health-started")
                health_started.set()
                await hold_health_cleanup.wait()

        async def close_database():
            calls.append("database")

        cleanup = load_cleanup_runtime_resources(
            cancel_orders, FakeBot(), FakeHealthRunner(), close_database
        )
        task = asyncio.create_task(cleanup(None, FakeHealthRunner()))
        await asyncio.wait_for(drain_started.wait(), timeout=1)
        task.cancel()
        await asyncio.wait_for(health_started.wait(), timeout=1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(calls, ["health-started"])
        hold_health_cleanup.set()

    async def test_cancels_and_awaits_every_tracked_task(self):
        namespace = load_cancel_order_tasks()
        finalized = []
        release = asyncio.Event()

        async def worker(name):
            try:
                await release.wait()
            finally:
                finalized.append(name)

        tasks = {
            asyncio.create_task(worker("first")),
            asyncio.create_task(worker("second")),
        }
        namespace["order_tasks"].update(tasks)
        for task in tasks:
            task.add_done_callback(namespace["order_tasks"].discard)

        await asyncio.sleep(0)
        await namespace["cancel_order_tasks"]()

        self.assertTrue(all(task.cancelled() for task in tasks))
        self.assertCountEqual(finalized, ["first", "second"])
        self.assertFalse(namespace["order_tasks"])


    async def test_inflight_message_handler_does_not_schedule_after_shutdown_barrier(self):
        namespace = load_cancel_order_tasks()
        commands_started = asyncio.Event()
        allow_commands_to_finish = asyncio.Event()

        class BlockingBot:
            async def process_commands(self, message):
                commands_started.set()
                await allow_commands_to_finish.wait()

        namespace["bot"] = BlockingBot()
        message = type("Message", (), {
            "author": type("Author", (), {"bot": False, "id": 123})(),
            "channel": type("Channel", (), {"id": 456})(),
            "content": "build a Discord bot",
            "id": 789,
        })()
        namespace.update({
            "GROX_OWNER_ID": 123,
            "CLIENT_CHANNEL_ID": 456,
            "is_order_message": lambda content: True,
            "reserve_order_slot": lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("shutdown must prevent order-slot reservation")
            ),
        })

        handler_source = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(handler_source.read_text(encoding="utf-8"))
        handler = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "on_message"
        )
        handler = ast.fix_missing_locations(
            ast.Module(body=[ast.AsyncFunctionDef(
                name=handler.name,
                args=handler.args,
                body=handler.body,
                decorator_list=[],
                returns=None,
                type_comment=None,
            )], type_ignores=[])
        )
        handler_namespace = {
            "asyncio": asyncio,
            "discord": type("Discord", (), {"Message": object}),
            "os": __import__("os"),
            "bot": namespace["bot"],
            "GROX_OWNER_ID": 123,
            "CLIENT_CHANNEL_ID": 456,
            "shutdown_requested": False,
        }
        exec(compile(handler, str(handler_source), "exec"), handler_namespace)
        task = asyncio.create_task(handler_namespace["on_message"](message))

        await asyncio.wait_for(commands_started.wait(), timeout=1)
        handler_namespace["shutdown_requested"] = True
        allow_commands_to_finish.set()
        await asyncio.wait_for(task, timeout=1)

        self.assertTrue(task.done())
        self.assertFalse(namespace["order_tasks"])

    async def test_startup_recovery_is_not_scheduled_after_shutdown(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "schedule_render_startup_recovery"
        )
        module = ast.fix_missing_locations(ast.Module(body=[function], type_ignores=[]))
        namespace = {
            "shutdown_requested": True,
            "render_startup_recovery_task": None,
            "order_tasks": set(),
            "asyncio": type("Asyncio", (), {
                "create_task": staticmethod(lambda *args, **kwargs: (_ for _ in ()).throw(
                    AssertionError("shutdown must prevent startup recovery scheduling")
                )),
            }),
        }
        exec(compile(module, str(source_path), "exec"), namespace)
        namespace["schedule_render_startup_recovery"]()
        self.assertIsNone(namespace["render_startup_recovery_task"])
        self.assertFalse(namespace["order_tasks"])
    async def test_signal_close_task_is_passed_to_cleanup_coordinator(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        main = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "main"
        )
        callback = next(
            node for node in ast.walk(main)
            if isinstance(node, ast.FunctionDef) and node.name == "request_shutdown"
        )
        self.assertIn("bot_close_task", {
            name for statement in callback.body if isinstance(statement, ast.Nonlocal)
            for name in statement.names
        })
        self.assertTrue(any(
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
            and node.value.func.attr == "create_task"
            for node in ast.walk(callback)
        ))
        self.assertTrue(any(
            isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "bot_close_task" for target in node.targets)
            and isinstance(node.value, ast.Constant)
            and node.value.value is None
            for node in ast.walk(main)
        ))

        cleanup_calls = [
            node for node in ast.walk(main)
            if isinstance(node, ast.Await)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "cleanup_runtime_resources"
        ]
        self.assertEqual(len(cleanup_calls), 1)
        self.assertEqual(len(cleanup_calls[0].value.args), 2)
        self.assertEqual(
            [arg.id for arg in cleanup_calls[0].value.args if isinstance(arg, ast.Name)],
            ["bot_close_task", "health_runner"],
        )

    async def test_waits_for_cancellation_resistant_task_before_returning(self):
        namespace = load_cancel_order_tasks()
        cancellation_seen = asyncio.Event()
        allow_exit = asyncio.Event()

        async def resistant_worker():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancellation_seen.set()
                await allow_exit.wait()
                raise

        task = asyncio.create_task(resistant_worker())
        namespace["order_tasks"].add(task)
        task.add_done_callback(namespace["order_tasks"].discard)
        shutdown = asyncio.create_task(namespace["cancel_order_tasks"]())

        await asyncio.wait_for(cancellation_seen.wait(), timeout=1)
        await asyncio.sleep(0)
        self.assertFalse(shutdown.done())

        allow_exit.set()
        await asyncio.wait_for(shutdown, timeout=1)
        self.assertTrue(task.cancelled())
        self.assertFalse(namespace["order_tasks"])

    async def test_resume_command_rejects_shutdown_before_database_access(self):
        calls = []

        class FakeResponse:
            async def send_message(self, content, *, ephemeral):
                calls.append(("response", content, ephemeral))

            async def defer(self, *, ephemeral):
                calls.append(("defer", ephemeral))

        class ForbiddenPool:
            def acquire(self):
                raise AssertionError("shutdown must prevent database access")

        namespace = {
            "discord": SimpleNamespace(Interaction=object),
            "GROX_OWNER_ID": 123,
            "shutdown_requested": True,
            "db_pool": ForbiddenPool(),
        }
        command = load_resume_order_command(namespace)
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=123),
            response=FakeResponse(),
        )

        await command(interaction, 41)

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "response")
        self.assertIn("завершує роботу", calls[0][1])
        self.assertTrue(calls[0][2])

    async def test_resume_command_stops_if_shutdown_begins_during_database_read(self):
        calls = []
        namespace = {"shutdown_requested": False}

        class FakeResponse:
            async def send_message(self, content, *, ephemeral):
                calls.append(("response", content, ephemeral))

            async def defer(self, *, ephemeral):
                calls.append(("defer", ephemeral))

        class FakeFollowup:
            async def send(self, content, *, ephemeral):
                calls.append(("followup", content, ephemeral))

        class FakeConnection:
            async def fetchrow(self, *_args):
                namespace["shutdown_requested"] = True
                return None

            async def fetchval(self, *_args):
                return 0

        class FakePool:
            def __init__(self):
                self.connection = FakeConnection()
                self.acquisitions = 0

            @asynccontextmanager
            async def acquire(self):
                self.acquisitions += 1
                yield self.connection

        pool = FakePool()
        namespace.update({
            "discord": SimpleNamespace(Interaction=object),
            "GROX_OWNER_ID": 123,
            "db_pool": pool,
        })
        command = load_resume_order_command(namespace)
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=123),
            response=FakeResponse(),
            followup=FakeFollowup(),
        )

        await command(interaction, 41)

        self.assertEqual(pool.acquisitions, 1)
        self.assertEqual([call[0] for call in calls], ["defer", "followup"])
        self.assertIn("завершує роботу", calls[-1][1])
        self.assertTrue(calls[-1][2])


if __name__ == "__main__":
    unittest.main()
