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
    namespace = {"asyncio": asyncio, "order_tasks": set()}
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
