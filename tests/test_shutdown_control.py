import asyncio
import unittest
from unittest import mock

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


    async def test_huge_delay_uses_bounded_cancellable_wait_chunks(self):
        event = asyncio.Event()
        observed_timeouts = []

        async def fake_wait_for(awaitable, timeout):
            awaitable.close()
            observed_timeouts.append(timeout)
            event.set()
            raise asyncio.TimeoutError

        with mock.patch("shutdown_control.asyncio.wait_for", fake_wait_for):
            self.assertTrue(await wait_or_shutdown(event, 10**400))

        self.assertEqual(observed_timeouts, [300])

if __name__ == "__main__":
    unittest.main()
