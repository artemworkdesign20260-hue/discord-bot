import ast
import asyncio
import unittest
from pathlib import Path
from unittest.mock import patch

from shutdown_control import sleep_in_chunks, wait_or_shutdown, wait_for_shutdown_request


class WaitOrShutdownTests(unittest.IsolatedAsyncioTestCase):
    def test_discord_supervisor_pauses_safely_on_unbounded_retry_after(self):
        main_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(main_path.read_text(encoding="utf-8"))
        main_function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "main"
        )
        http_handler = next(
            handler
            for node in ast.walk(main_function)
            if isinstance(node, ast.Try)
            for handler in node.handlers
            if isinstance(handler.type, ast.Attribute)
            and handler.type.attr == "HTTPException"
            and isinstance(handler.type.value, ast.Name)
            and handler.type.value.id == "discord"
        )
        nested_value_error = next(
            handler
            for node in ast.walk(http_handler)
            if isinstance(node, ast.Try)
            for handler in node.handlers
            if isinstance(handler.type, ast.Name)
            and handler.type.id == "ValueError"
        )
        wait_calls = [
            node for node in ast.walk(nested_value_error)
            if isinstance(node, ast.Await)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "wait_for_shutdown_request"
        ]
        self.assertTrue(wait_calls)


    async def test_returns_true_when_shutdown_was_already_requested(self):
        event = asyncio.Event()
        event.set()
        self.assertTrue(await wait_or_shutdown(event, 30))

    async def test_wait_for_shutdown_request_blocks_until_event_is_set(self):
        event = asyncio.Event()
        waiter = asyncio.create_task(wait_for_shutdown_request(event))
        await asyncio.sleep(0)
        self.assertFalse(waiter.done())
        event.set()
        await asyncio.wait_for(waiter, timeout=0.1)
        self.assertTrue(waiter.done())

    async def test_returns_false_after_timeout(self):
        event = asyncio.Event()
        self.assertFalse(await wait_or_shutdown(event, 0.01))

    async def test_wakes_immediately_when_shutdown_is_requested(self):
        event = asyncio.Event()
        waiter = asyncio.create_task(wait_or_shutdown(event, 30))
        await asyncio.sleep(0)
        event.set()
        self.assertTrue(await waiter)

    async def test_zero_delay_returns_current_event_state(self):
        event = asyncio.Event()
        self.assertFalse(await wait_or_shutdown(event, 0))
        event.set()
        self.assertTrue(await wait_or_shutdown(event, 0))

    async def test_long_wait_is_split_without_shortening_total_delay(self):
        event = asyncio.Event()
        observed = []

        async def fake_wait_for(awaitable, *, timeout):
            awaitable.close()
            observed.append(timeout)
            raise asyncio.TimeoutError

        with patch("shutdown_control.asyncio.wait_for", fake_wait_for):
            self.assertFalse(await wait_or_shutdown(event, 7201))

        self.assertEqual(observed, [3600, 3600, 1])

    async def test_long_wait_stops_between_chunks_when_shutdown_is_requested(self):
        event = asyncio.Event()
        observed = []

        async def fake_wait_for(awaitable, *, timeout):
            awaitable.close()
            observed.append(timeout)
            if len(observed) == 2:
                event.set()
                return True
            raise asyncio.TimeoutError

        with patch("shutdown_control.asyncio.wait_for", fake_wait_for):
            self.assertTrue(await wait_or_shutdown(event, 10000))

        self.assertEqual(observed, [3600, 3600])

    async def test_sleep_in_chunks_preserves_full_delay(self):
        observed = []

        async def fake_sleep(delay):
            observed.append(delay)

        with patch("shutdown_control.asyncio.sleep", fake_sleep):
            await sleep_in_chunks(7201)

        self.assertEqual(observed, [3600, 3600, 1])

    async def test_sleep_in_chunks_propagates_cancellation(self):
        task = asyncio.create_task(sleep_in_chunks(10000))
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_rejects_non_finite_delay(self):
        for value in (float("inf"), float("-inf"), float("nan")):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    await wait_or_shutdown(asyncio.Event(), value)


if __name__ == "__main__":
    unittest.main()
