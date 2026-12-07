import asyncio
import unittest

from shutdown_control import wait_or_shutdown


class WaitOrShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def test_returns_true_when_shutdown_was_already_requested(self):
        event = asyncio.Event()
        event.set()
        self.assertTrue(await wait_or_shutdown(event, 30))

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


if __name__ == "__main__":
    unittest.main()
