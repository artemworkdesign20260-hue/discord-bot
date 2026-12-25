import asyncio
import unittest
from unittest import mock

from shutdown_control import wait_or_shutdown, wait_for_retry_delay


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

    async def test_retry_delay_wait_is_cancellable_by_task_cancellation(self):
        waiter = asyncio.create_task(wait_for_retry_delay(10**400))
        await asyncio.sleep(0)
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter

    async def test_extreme_finite_delay_parks_without_retrying_early(self):
        event = asyncio.Event()
        waiter = asyncio.create_task(wait_or_shutdown(event, "1e1000000"))
        await asyncio.sleep(0)
        self.assertFalse(waiter.done())
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter

    async def test_non_finite_delay_is_rejected(self):
        with self.assertRaises(ValueError):
            await wait_for_retry_delay("Infinity")

if __name__ == "__main__":
    unittest.main()
