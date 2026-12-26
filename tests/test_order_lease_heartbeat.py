import asyncio
import unittest

from order_lease_heartbeat import OrderLeaseHeartbeat, wait_for_detached_renewals


class OrderLeaseHeartbeatTests(unittest.IsolatedAsyncioTestCase):
    async def _worker(self):
        await asyncio.Event().wait()

    async def test_successful_renewals_keep_worker_running_until_stopped(self):
        renewals = 0

        async def renew():
            nonlocal renewals
            renewals += 1
            return True

        worker = asyncio.create_task(self._worker())
        heartbeat = OrderLeaseHeartbeat(renew, worker, interval_seconds=0.005)
        heartbeat.start()
        await asyncio.sleep(0.025)
        self.assertGreaterEqual(renewals, 2)
        self.assertFalse(heartbeat.lost)
        self.assertFalse(worker.done())
        await heartbeat.stop()
        with self.assertRaisesRegex(RuntimeError, "already been started"):
            heartbeat.start()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_false_renewal_marks_lost_and_cancels_worker(self):
        called = asyncio.Event()

        async def renew():
            called.set()
            return False

        worker = asyncio.create_task(self._worker())
        heartbeat = OrderLeaseHeartbeat(renew, worker, interval_seconds=0.005)
        heartbeat.start()
        await asyncio.wait_for(called.wait(), timeout=1)
        with self.assertRaises(asyncio.CancelledError):
            await worker
        self.assertTrue(heartbeat.lost)
        self.assertIsNone(heartbeat.failure)
        await heartbeat.stop()

    async def test_database_error_fails_closed_and_is_retained(self):
        called = asyncio.Event()
        error = ConnectionError("database unavailable")

        async def renew():
            called.set()
            raise error

        worker = asyncio.create_task(self._worker())
        heartbeat = OrderLeaseHeartbeat(renew, worker, interval_seconds=0.005)
        heartbeat.start()
        await asyncio.wait_for(called.wait(), timeout=1)
        with self.assertRaises(asyncio.CancelledError):
            await worker
        self.assertTrue(heartbeat.lost)
        self.assertIs(heartbeat.failure, error)
        await heartbeat.stop()

    async def test_stop_cancels_and_awaits_heartbeat_without_cancelling_worker(self):
        async def renew():
            return True

        worker = asyncio.create_task(self._worker())
        heartbeat = OrderLeaseHeartbeat(renew, worker, interval_seconds=10)
        heartbeat.start()
        await heartbeat.stop()
        self.assertFalse(worker.done())
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_stop_detaches_cancellation_resistant_renewal(self):
        started = asyncio.Event()
        renewal_cancelled = asyncio.Event()
        allow_renewal_exit = asyncio.Event()
        renewal_finished = asyncio.Event()

        async def renew():
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                renewal_cancelled.set()
                await allow_renewal_exit.wait()
                renewal_finished.set()
                raise

        worker = asyncio.create_task(self._worker())
        heartbeat = OrderLeaseHeartbeat(
            renew, worker, interval_seconds=0.001, renew_timeout_seconds=10
        )
        heartbeat.start()
        await asyncio.wait_for(started.wait(), timeout=1)

        # Explicit shutdown must return even if the renewal suppresses
        # cancellation; its late database outcome is fenced by PostgreSQL.
        await asyncio.wait_for(heartbeat.stop(), timeout=0.1)
        await asyncio.wait_for(renewal_cancelled.wait(), timeout=1)
        self.assertFalse(worker.done())
        self.assertEqual(len(heartbeat._detached_renewals), 1)
        self.assertFalse(await wait_for_detached_renewals(timeout_seconds=0.01))

        allow_renewal_exit.set()
        await asyncio.wait_for(renewal_finished.wait(), timeout=1)
        await asyncio.sleep(0)
        self.assertEqual(len(heartbeat._detached_renewals), 0)
        self.assertTrue(await wait_for_detached_renewals(timeout_seconds=0.01))
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_start_is_single_use(self):
        async def renew():
            return True

        worker = asyncio.create_task(self._worker())
        heartbeat = OrderLeaseHeartbeat(renew, worker, interval_seconds=1)
        heartbeat.start()
        with self.assertRaisesRegex(RuntimeError, "already been started"):
            heartbeat.start()
        await heartbeat.stop()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_non_finite_interval_is_rejected(self):
        async def renew():
            return True

        worker = asyncio.create_task(self._worker())
        try:
            for interval in (float("nan"), float("inf")):
                with self.subTest(interval=interval):
                    with self.assertRaises(ValueError):
                        OrderLeaseHeartbeat(renew, worker, interval_seconds=interval)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)


    async def test_worker_completion_stops_heartbeat_without_extra_renewal(self):
        renewals = 0

        async def renew():
            nonlocal renewals
            renewals += 1
            return True

        async def short_worker():
            await asyncio.sleep(0.01)
            return "finished"

        worker = asyncio.create_task(short_worker())
        heartbeat = OrderLeaseHeartbeat(renew, worker, interval_seconds=0.1)
        heartbeat.start()
        self.assertEqual(await asyncio.wait_for(worker, timeout=1), "finished")
        await asyncio.wait_for(heartbeat._heartbeat_task, timeout=1)
        self.assertEqual(renewals, 0)
        self.assertFalse(heartbeat.lost)
        await heartbeat.stop()

    async def test_non_boolean_truthy_renewal_fails_closed(self):
        called = asyncio.Event()

        async def renew():
            called.set()
            return 1

        worker = asyncio.create_task(self._worker())
        heartbeat = OrderLeaseHeartbeat(renew, worker, interval_seconds=0.005)
        heartbeat.start()
        await asyncio.wait_for(called.wait(), timeout=1)
        with self.assertRaises(asyncio.CancelledError):
            await worker
        self.assertTrue(heartbeat.lost)
        await heartbeat.stop()


    async def test_stop_cancels_in_flight_renewal_and_awaits_it(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def renew():
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        worker = asyncio.create_task(self._worker())
        heartbeat = OrderLeaseHeartbeat(renew, worker, interval_seconds=0.001)
        heartbeat.start()
        await asyncio.wait_for(started.wait(), timeout=1)
        await heartbeat.stop()
        self.assertTrue(cancelled.is_set())
        self.assertFalse(heartbeat.lost)
        self.assertFalse(worker.done())
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_completed_worker_cannot_be_started(self):
        async def renew():
            return True

        async def finished():
            return None

        worker = asyncio.create_task(finished())
        await worker
        with self.assertRaises((TypeError, ValueError)):
            OrderLeaseHeartbeat(renew, worker, interval_seconds=1)


    async def test_stalled_renewal_times_out_and_cancels_worker(self):
        started = asyncio.Event()

        async def renew():
            started.set()
            await asyncio.Event().wait()
            return True

        worker = asyncio.create_task(self._worker())
        heartbeat = OrderLeaseHeartbeat(
            renew,
            worker,
            interval_seconds=0.001,
            renew_timeout_seconds=0.01,
        )
        heartbeat.start()
        await asyncio.wait_for(started.wait(), timeout=1)
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(worker, timeout=1)
        self.assertTrue(heartbeat.lost)
        self.assertIsInstance(heartbeat.failure, TimeoutError)
        await heartbeat.stop()

    async def test_huge_integer_interval_is_rejected_cleanly(self):
        async def renew():
            return True

        worker = asyncio.create_task(self._worker())
        try:
            with self.assertRaises(ValueError):
                OrderLeaseHeartbeat(renew, worker, interval_seconds=10**1000)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_invalid_renew_timeout_is_rejected(self):
        async def renew():
            return True

        worker = asyncio.create_task(self._worker())
        try:
            with self.assertRaises(ValueError):
                OrderLeaseHeartbeat(
                    renew, worker, interval_seconds=1, renew_timeout_seconds=0
                )
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_invalid_interval_is_rejected(self):
        async def renew():
            return True

        worker = asyncio.create_task(self._worker())
        try:
            with self.assertRaises(ValueError):
                OrderLeaseHeartbeat(renew, worker, interval_seconds=0)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)


    async def test_cancellation_resistant_renewal_cannot_delay_worker_cancellation(self):
        started = asyncio.Event()
        cancellation_received = asyncio.Event()
        allow_renewal_exit = asyncio.Event()
        renewal_finished = asyncio.Event()

        async def renew():
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancellation_received.set()
                await allow_renewal_exit.wait()
                renewal_finished.set()
                raise

        worker = asyncio.create_task(self._worker())
        heartbeat = OrderLeaseHeartbeat(
            renew, worker, interval_seconds=0.001, renew_timeout_seconds=0.01
        )
        heartbeat.start()
        await asyncio.wait_for(started.wait(), timeout=1)

        # A renewal coroutine that suppresses cancellation must not hold the
        # supervisor hostage beyond the configured timeout.
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(worker, timeout=0.2)
        self.assertTrue(heartbeat.lost)
        self.assertIsInstance(heartbeat.failure, TimeoutError)
        await asyncio.wait_for(cancellation_received.wait(), timeout=1)

        allow_renewal_exit.set()
        await asyncio.wait_for(renewal_finished.wait(), timeout=1)
        await heartbeat.stop()



if __name__ == "__main__":
    unittest.main()
