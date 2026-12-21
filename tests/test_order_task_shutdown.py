import ast
import asyncio
from pathlib import Path
import unittest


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


class OrderTaskShutdownTests(unittest.IsolatedAsyncioTestCase):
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


if __name__ == "__main__":
    unittest.main()
