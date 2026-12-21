"""Fail-closed heartbeat supervision for a single fenced order worker.

This module is deliberately independent of the runtime until the complete
worker lifecycle is migrated. A renewal failure means ownership is uncertain:
the supervised worker is cancelled rather than allowed to continue.
"""
from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable


RenewLease = Callable[[], Awaitable[bool]]


class OrderLeaseHeartbeat:
    """Renew one order lease and cancel its worker if renewal cannot be proven."""

    def __init__(
        self,
        renew: RenewLease,
        worker_task: asyncio.Task,
        *,
        interval_seconds: float,
        renew_timeout_seconds: float = 10.0,
    ) -> None:
        if not callable(renew):
            raise TypeError("renew must be callable")
        if not isinstance(worker_task, asyncio.Task):
            raise TypeError("worker_task must be an asyncio.Task")
        if worker_task.done():
            raise ValueError("worker_task must still be running")
        if isinstance(interval_seconds, bool) or not isinstance(interval_seconds, (int, float)):
            raise TypeError("interval_seconds must be a number")
        try:
            interval_value = float(interval_seconds)
            timeout_value = float(renew_timeout_seconds)
        except OverflowError as error:
            raise ValueError("heartbeat intervals must be finite and positive") from error
        if not math.isfinite(interval_value) or interval_value <= 0:
            raise ValueError("interval_seconds must be finite and positive")
        if isinstance(renew_timeout_seconds, bool) or not isinstance(renew_timeout_seconds, (int, float)):
            raise TypeError("renew_timeout_seconds must be a number")
        if not math.isfinite(timeout_value) or timeout_value <= 0:
            raise ValueError("renew_timeout_seconds must be finite and positive")

        self._renew = renew
        self._worker_task = worker_task
        self._interval_seconds = interval_value
        self._renew_timeout_seconds = timeout_value
        self._heartbeat_task: asyncio.Task | None = None
        self._started = False
        self._lost = asyncio.Event()
        self._failure: Exception | None = None
        self._detached_renewals: set[asyncio.Task] = set()

    @property
    def lost(self) -> bool:
        """Whether this supervisor could no longer prove lease ownership."""
        return self._lost.is_set()

    @property
    def failure(self) -> Exception | None:
        """The renewal exception, if ownership became uncertain due to an error."""
        return self._failure

    def start(self) -> None:
        """Start the heartbeat exactly once."""
        if self._started:
            raise RuntimeError("heartbeat has already been started")
        if self._worker_task.done():
            raise RuntimeError("cannot supervise a completed worker task")
        task = asyncio.create_task(
            self._run(),
            name=f"order-lease-heartbeat-{id(self)}",
        )
        self._heartbeat_task = task
        self._started = True

    def _detach_renewal(self, task: asyncio.Task) -> None:
        """Keep a cancellation-resistant renewal alive and consume its result."""
        self._detached_renewals.add(task)
        task.add_done_callback(self._consume_task_result)

    def _consume_task_result(self, task: asyncio.Task) -> None:
        """Retrieve a detached renewal's result and release its strong reference."""
        self._detached_renewals.discard(task)
        if task.cancelled():
            return
        try:
            task.exception()
        except asyncio.CancelledError:
            pass

    async def _run(self) -> None:
        renew_task: asyncio.Task | None = None
        try:
            while True:
                done, _ = await asyncio.wait(
                    {self._worker_task},
                    timeout=self._interval_seconds,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if done:
                    return
                renew_task = asyncio.create_task(self._renew())
                done, _ = await asyncio.wait(
                    {renew_task},
                    timeout=self._renew_timeout_seconds,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    # wait_for() waits for cancellation cleanup to finish. A
                    # cancellation-resistant renewal could therefore prevent
                    # the supervisor from cancelling the worker. Mark lease
                    # ownership lost first, then detach the bounded DB renewal.
                    self._failure = TimeoutError("lease renewal timed out")
                    self._lost.set()
                    renew_task.cancel()
                    self._detach_renewal(renew_task)
                    renew_task = None
                    break

                try:
                    renewed = renew_task.result()
                except asyncio.CancelledError:
                    renew_task = None
                    self._lost.set()
                    break
                except Exception as error:
                    renew_task = None
                    self._failure = error
                    self._lost.set()
                    break

                renew_task = None
                if renewed is not True:
                    self._lost.set()
                    break
        except asyncio.CancelledError:
            raise
        finally:
            if renew_task is not None and not renew_task.done():
                renew_task.cancel()
                # Give ordinary cancellation handlers one scheduling turn so
                # stop() observes completed cleanup, without awaiting a
                # coroutine that may suppress cancellation indefinitely.
                await asyncio.sleep(0)
                if renew_task.done():
                    self._consume_task_result(renew_task)
                else:
                    self._detach_renewal(renew_task)
            if self._lost.is_set() and not self._worker_task.done():
                self._worker_task.cancel()

    async def stop(self) -> None:
        """Cancel and await the heartbeat task; safe on every worker exit path."""
        task = self._heartbeat_task
        if task is None:
            return
        self._heartbeat_task = None
        if not task.done():
            task.cancel()
        # gather(return_exceptions=True) absorbs cancellation of the
        # heartbeat child, but still propagates cancellation of this caller.
        # A bare try/except CancelledError here would swallow worker shutdown
        # cancellation when it arrives while stop() is awaiting the child.
        await asyncio.gather(task, return_exceptions=True)
