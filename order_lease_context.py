"""Pool-backed lease context used by one active Grox Discord order worker.

The runtime claims before processing, starts heartbeat supervision, fences
active writes, and finalizes terminal state. It never releases an active lease
as a generic cleanup action.
"""
from __future__ import annotations

import asyncio
import json
import math
import uuid
from dataclasses import asdict, is_dataclass

from order_lease_heartbeat import OrderLeaseHeartbeat
from order_lease_persistence import (
    OrderFinalizationBlocked,
    OrderLeaseOwnershipLost,
    persist_active_order_snapshot,
)

from order_operation_ledger import (
    authorize_operation_submission,
    ensure_operation_planned,
    record_operation_observation,
)
from order_leases import (
    UnresolvedOrderOperations,
    TERMINAL_ORDER_STATUSES,
    claim_order_lease,
    finalize_order_lease,
    renew_order_lease,
)


class OrderLeaseContext:
    """Own the pool access and fencing identity for one claimed order."""

    def __init__(
        self,
        pool,
        *,
        order_id: int,
        owner_id: uuid.UUID,
        generation: int,
        lease_seconds: int,
        heartbeat_interval_seconds: float,
        renew_timeout_seconds: float,
    ) -> None:
        if pool is None or not callable(getattr(pool, "acquire", None)):
            raise TypeError("pool must provide acquire()")
        if isinstance(order_id, bool) or not isinstance(order_id, int) or order_id <= 0:
            raise ValueError("order_id must be a positive integer")
        if not isinstance(owner_id, uuid.UUID):
            raise TypeError("owner_id must be a uuid.UUID")
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
            raise ValueError("generation must be a positive integer")
        if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int):
            raise TypeError("lease_seconds must be an integer")
        if not 5 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds must be between 5 and 3600")
        for name, value in (
            ("heartbeat_interval_seconds", heartbeat_interval_seconds),
            ("renew_timeout_seconds", renew_timeout_seconds),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(f"{name} must be a number")
            try:
                valid = math.isfinite(float(value)) and float(value) > 0
            except OverflowError:
                valid = False
            if not valid:
                raise ValueError(f"{name} must be finite and positive")
        if heartbeat_interval_seconds + renew_timeout_seconds >= lease_seconds:
            raise ValueError("heartbeat interval plus renewal timeout must be below lease TTL")

        self._pool = pool
        self.order_id = order_id
        self.owner_id = owner_id
        self.generation = generation
        self.lease_seconds = lease_seconds
        self._heartbeat_interval_seconds = float(heartbeat_interval_seconds)
        self._renew_timeout_seconds = float(renew_timeout_seconds)
        self._heartbeat: OrderLeaseHeartbeat | None = None
        self._heartbeat_active = False
        self._finalized = False
        self._finalization_started = False
        self._write_lock = asyncio.Lock()
        self._heartbeat_stop_lock = asyncio.Lock()

    @classmethod
    async def claim(
        cls,
        pool,
        *,
        order_id: int,
        owner_id: uuid.UUID,
        lease_seconds: int = 90,
        heartbeat_interval_seconds: float = 25.0,
        renew_timeout_seconds: float = 10.0,
    ) -> "OrderLeaseContext | None":
        """Claim an active row once; return None if another owner holds it."""
        # Validate all local configuration before touching PostgreSQL. A bad
        # heartbeat setting must never leave behind a claimed lease.
        context = cls(
            pool,
            order_id=order_id,
            owner_id=owner_id,
            generation=1,
            lease_seconds=lease_seconds,
            heartbeat_interval_seconds=heartbeat_interval_seconds,
            renew_timeout_seconds=renew_timeout_seconds,
        )
        async with pool.acquire() as connection:
            generation = await claim_order_lease(
                connection,
                order_id=order_id,
                owner_id=owner_id,
                lease_seconds=lease_seconds,
            )
        if generation is None:
            return None
        context.generation = generation
        return context

    @property
    def lost(self) -> bool:
        return self._heartbeat is not None and self._heartbeat.lost

    @property
    def failure(self) -> Exception | None:
        return self._heartbeat.failure if self._heartbeat is not None else None

    def start_heartbeat(self, worker_task) -> None:
        if self._finalized or self._finalization_started:
            raise RuntimeError("lease context is already finalized or finalizing")
        if self._heartbeat is not None:
            raise RuntimeError("lease heartbeat has already been started")
        self._heartbeat = OrderLeaseHeartbeat(
            self.renew,
            worker_task,
            interval_seconds=self._heartbeat_interval_seconds,
            renew_timeout_seconds=self._renew_timeout_seconds,
        )
        self._heartbeat.start()
        self._heartbeat_active = True

    async def renew(self) -> bool:
        if self._finalized or self._finalization_started:
            # Finalization deliberately stops the heartbeat before its
            # terminal CAS. Treat this narrow shutdown window as neutral,
            # not as lease loss: False would make the supervisor cancel the
            # worker that is currently performing the finalization.
            return True
        async with self._pool.acquire() as connection:
            return await renew_order_lease(
                connection,
                order_id=self.order_id,
                owner_id=self.owner_id,
                generation=self.generation,
                lease_seconds=self.lease_seconds,
            )

    async def save_active(self, order) -> None:
        if getattr(order, "order_id", None) != self.order_id:
            raise ValueError("order does not match this lease context")
        async with self._write_lock:
            # Recheck after acquiring the lock: finalize() may have started
            # while this write was waiting behind another database operation.
            if self._finalized or self._finalization_started:
                raise RuntimeError("cannot save through a finalized or finalizing lease context")
            if self._heartbeat is None or not self._heartbeat_active:
                raise RuntimeError("active-order writes require a running heartbeat")
            if self.lost:
                raise OrderLeaseOwnershipLost("lease heartbeat has lost ownership")
            async with self._pool.acquire() as connection:
                await persist_active_order_snapshot(
                    connection,
                    order,
                    owner_id=self.owner_id,
                    generation=self.generation,
                )

    async def finalize(self, order) -> None:
        """Stop renewals, then CAS the terminal snapshot under this fence."""
        if self._finalized or self._finalization_started:
            raise RuntimeError("lease context is already finalized or finalizing")
        if not is_dataclass(order) or isinstance(order, type):
            raise TypeError("order must be a dataclass instance")
        if getattr(order, "order_id", None) != self.order_id:
            raise ValueError("order does not match this lease context")
        status = getattr(order, "status", None)
        if status not in TERMINAL_ORDER_STATUSES:
            raise ValueError("order must have a supported terminal status")
        if self._heartbeat is None:
            raise RuntimeError("heartbeat must be started before finalization")
        # Consume the one terminal-attempt right before the first await. This
        # serializes concurrent finalize() calls and prevents retries after an
        # ambiguous database exception or a rejected compare-and-set.
        self._finalization_started = True
        await self.stop_heartbeat()
        if self._heartbeat is not None and self._heartbeat.lost:
            raise OrderLeaseOwnershipLost("lease heartbeat lost ownership before finalization")

        payload = json.dumps(asdict(order), ensure_ascii=False, allow_nan=False)
        async with self._write_lock:
            async with self._pool.acquire() as connection:
                try:
                    finalized = await finalize_order_lease(
                        connection,
                        order_id=self.order_id,
                        status=status,
                        payload=payload,
                        owner_id=self.owner_id,
                        generation=self.generation,
                    )
                except UnresolvedOrderOperations as error:
                    raise OrderFinalizationBlocked(
                        f"order #{self.order_id} cannot finalize while provider work is unresolved"
                    ) from error
        if not finalized:
            raise OrderLeaseOwnershipLost(
                f"order #{self.order_id} terminal transition was rejected by the live lease fence"
            )
        self._finalized = True

    async def _run_ledger_operation(self, operation, **kwargs):
        """Run one durable ledger transition under this context's live fence.

        The shared write lock orders ledger writes against active snapshots and
        terminal finalization. PostgreSQL remains the authoritative
        owner/generation/expiry fence inside each ledger transaction.
        """
        async with self._write_lock:
            if self._finalized or self._finalization_started:
                raise RuntimeError("cannot write operation ledger through a finalized or finalizing lease context")
            if self._heartbeat is None or not self._heartbeat_active:
                raise RuntimeError("operation-ledger writes require a running heartbeat")
            if self.lost:
                raise OrderLeaseOwnershipLost("lease heartbeat has lost ownership")
            async with self._pool.acquire() as connection:
                return await operation(
                    connection,
                    order_id=self.order_id,
                    owner_id=self.owner_id,
                    generation=self.generation,
                    **kwargs,
                )

    async def plan_operation(
        self,
        *,
        operation_key: str,
        provider: str,
        operation_kind: str,
        provider_identity: dict,
        fingerprint_version: str,
        request_fingerprint: str,
    ):
        """Persist immutable provider intent before any external submission."""
        return await self._run_ledger_operation(
            ensure_operation_planned,
            operation_key=operation_key,
            provider=provider,
            operation_kind=operation_kind,
            provider_identity=provider_identity,
            fingerprint_version=fingerprint_version,
            request_fingerprint=request_fingerprint,
        )

    async def authorize_operation_submission(self, *, operation_key: str):
        """Persist SUBMISSION_POSSIBLE before the first provider request."""
        return await self._run_ledger_operation(
            authorize_operation_submission,
            operation_key=operation_key,
        )

    async def record_operation_observation(
        self,
        *,
        operation_key: str,
        expected_state: str,
        observation_state: str,
        evidence: dict,
    ):
        """Persist provider evidence under the current live lease generation."""
        return await self._run_ledger_operation(
            record_operation_observation,
            operation_key=operation_key,
            expected_state=expected_state,
            observation_state=observation_state,
            evidence=evidence,
        )

    async def stop_heartbeat(self) -> None:
        """Await heartbeat cleanup without releasing or changing the lease."""
        async with self._heartbeat_stop_lock:
            if self._heartbeat is not None and self._heartbeat_active:
                try:
                    await self._heartbeat.stop()
                finally:
                    # Even if the caller is cancelled while joining shutdown,
                    # active writes must not treat this context as supervised.
                    self._heartbeat_active = False
