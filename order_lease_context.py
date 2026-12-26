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
    OrderLeaseFinalizationPreparationFailed,
    OrderLeaseFinalizationUncertain,
    OrderLeaseOwnershipLost,
    OrderLeasePersistenceUncertain,
    persist_active_order_snapshot,
)
from order_operation_ledger import (
    OperationLedgerError,
    OperationLeaseLost,
    authorize_operation_submission,
    ensure_operation_planned,
    get_provider_operation,
    record_operation_observation,
)
from order_leases import (
    TERMINAL_ORDER_STATUSES,
    claim_order_lease,
    claim_resumable_order_lease,
    finalize_order_lease,
    renew_order_lease,
    release_pre_render_token_reservation,
    reserve_pre_render_token_reservation,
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
        return await cls._claim(
            pool,
            order_id=order_id,
            owner_id=owner_id,
            lease_seconds=lease_seconds,
            heartbeat_interval_seconds=heartbeat_interval_seconds,
            renew_timeout_seconds=renew_timeout_seconds,
            resumable=False,
        )

    @classmethod
    async def claim_resumable(
        cls,
        pool,
        *,
        order_id: int,
        owner_id: uuid.UUID,
        lease_seconds: int = 90,
        heartbeat_interval_seconds: float = 25.0,
        renew_timeout_seconds: float = 10.0,
        expected_status: str | None = None,
    ) -> "OrderLeaseContext | None":
        """Atomically move a recoverable order to IN_PROGRESS and claim it."""
        return await cls._claim(
            pool,
            order_id=order_id,
            owner_id=owner_id,
            lease_seconds=lease_seconds,
            heartbeat_interval_seconds=heartbeat_interval_seconds,
            renew_timeout_seconds=renew_timeout_seconds,
            resumable=True,
            expected_status=expected_status,
        )

    @classmethod
    async def claim_in_transaction(
        cls,
        pool,
        connection,
        *,
        order_id: int,
        owner_id: uuid.UUID,
        lease_seconds: int = 90,
        heartbeat_interval_seconds: float = 25.0,
        renew_timeout_seconds: float = 10.0,
    ) -> "OrderLeaseContext | None":
        """Claim a newly inserted order using its creation transaction.

        The caller owns the transaction. Keeping INSERT and this fenced UPDATE
        in the same transaction prevents startup recovery from observing an
        unclaimed, committed WAITING_TZ row between the two operations.
        """
        is_in_transaction = getattr(connection, "is_in_transaction", None)
        if not callable(is_in_transaction) or not is_in_transaction():
            raise RuntimeError(
                "claim_in_transaction requires an active caller-owned database transaction"
            )

        context = cls(
            pool,
            order_id=order_id,
            owner_id=owner_id,
            generation=1,
            lease_seconds=lease_seconds,
            heartbeat_interval_seconds=heartbeat_interval_seconds,
            renew_timeout_seconds=renew_timeout_seconds,
        )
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

    @classmethod
    async def _claim(
        cls,
        pool,
        *,
        order_id: int,
        owner_id: uuid.UUID,
        lease_seconds: int,
        heartbeat_interval_seconds: float,
        renew_timeout_seconds: float,
        resumable: bool,
        expected_status: str | None = None,
    ) -> "OrderLeaseContext | None":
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
            claim = claim_resumable_order_lease if resumable else claim_order_lease
            claim_arguments = {
                "order_id": order_id,
                "owner_id": owner_id,
                "lease_seconds": lease_seconds,
            }
            if resumable:
                claim_arguments["expected_status"] = expected_status
            generation = await claim(connection, **claim_arguments)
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


    async def reserve_pre_render_token_reservation(
        self, token_fingerprint: str, bot_id: str
    ) -> bool:
        """Reserve shared Discord identity only while this exact live lease is locked."""
        async with self._write_lock:
            if self._finalized or self._finalization_started:
                raise RuntimeError("cannot reserve a token after finalization")
            if self._heartbeat is None or not self._heartbeat_active or self.lost:
                raise OrderLeaseOwnershipLost(
                    "cannot prove active lease ownership for token reservation"
                )
            try:
                async with self._pool.acquire() as connection:
                    reserved = await reserve_pre_render_token_reservation(
                        connection,
                        order_id=self.order_id,
                        token_fingerprint=token_fingerprint,
                        bot_id=bot_id,
                        owner_id=self.owner_id,
                        generation=self.generation,
                    )
            except OrderLeaseOwnershipLost:
                raise
            except Exception as error:
                raise OrderLeaseOwnershipLost(
                    "could not verify lease ownership for token reservation"
                ) from error

            if reserved is None:
                raise OrderLeaseOwnershipLost(
                    "token reservation rejected by the order lease fence"
                )
            return reserved


    async def release_pre_render_token_reservation(self, token_fingerprint: str) -> bool:
        """Release shared token state only while this exact live lease is locked."""
        async with self._write_lock:
            if self._finalized or self._finalization_started:
                raise RuntimeError("cannot release a token reservation after finalization")
            if self._heartbeat is None or not self._heartbeat_active or self.lost:
                raise OrderLeaseOwnershipLost(
                    "cannot prove active lease ownership for token reservation release"
                )
            try:
                async with self._pool.acquire() as connection:
                    released = await release_pre_render_token_reservation(
                        connection,
                        order_id=self.order_id,
                        token_fingerprint=token_fingerprint,
                        owner_id=self.owner_id,
                        generation=self.generation,
                    )
            except OrderLeaseOwnershipLost:
                raise
            except Exception as error:
                # A database error cannot prove that this worker still owns
                # shared state. Treat the outcome as ownership-uncertain and
                # stop all later notifications/provider actions.
                raise OrderLeaseOwnershipLost(
                    "could not verify lease ownership for token reservation release"
                ) from error

            if released is None:
                raise OrderLeaseOwnershipLost(
                    "token reservation release rejected by the order lease fence"
                )
            return released


    async def get_provider_operation(self, operation_key: str):
        """Read an operation only while this context's exact lease is live."""
        async with self._write_lock:
            self._require_active_lease_for_operation()
            try:
                async with self._pool.acquire() as connection:
                    return await get_provider_operation(
                        connection,
                        order_id=self.order_id,
                        operation_key=operation_key,
                        owner_id=self.owner_id,
                        generation=self.generation,
                    )
            except OperationLeaseLost as error:
                raise OrderLeaseOwnershipLost(
                    "provider operation read rejected by the order lease fence"
                ) from error
            except (OrderLeaseOwnershipLost, OperationLedgerError):
                raise
            except Exception as error:
                raise OrderLeaseOwnershipLost(
                    "could not verify lease ownership for provider operation read"
                ) from error

    async def plan_provider_operation(self, **operation):
        """Persist immutable provider intent while this worker owns the order."""
        async with self._write_lock:
            self._require_active_lease_for_operation()
            try:
                async with self._pool.acquire() as connection:
                    return await ensure_operation_planned(
                        connection,
                        order_id=self.order_id,
                        owner_id=self.owner_id,
                        generation=self.generation,
                        **operation,
                    )
            except OperationLeaseLost as error:
                raise OrderLeaseOwnershipLost(
                    "provider operation planning rejected by the order lease fence"
                ) from error
            except (OrderLeaseOwnershipLost, OperationLedgerError):
                raise
            except Exception as error:
                raise OrderLeaseOwnershipLost(
                    "could not verify lease ownership while planning provider operation"
                ) from error

    async def authorize_provider_operation(self, *, operation_key: str):
        """Commit the one permitted provider submission attempt before I/O."""
        async with self._write_lock:
            self._require_active_lease_for_operation()
            try:
                async with self._pool.acquire() as connection:
                    return await authorize_operation_submission(
                        connection,
                        order_id=self.order_id,
                        operation_key=operation_key,
                        owner_id=self.owner_id,
                        generation=self.generation,
                    )
            except OperationLeaseLost as error:
                raise OrderLeaseOwnershipLost(
                    "provider submission authorization rejected by the order lease fence"
                ) from error
            except (OrderLeaseOwnershipLost, OperationLedgerError):
                raise
            except Exception as error:
                raise OrderLeaseOwnershipLost(
                    "could not verify lease ownership before provider submission"
                ) from error

    async def observe_provider_operation(
        self,
        *,
        operation_key: str,
        expected_state: str,
        observation_state: str,
        evidence: dict,
    ):
        """Persist provider evidence only under the current live order fence."""
        async with self._write_lock:
            self._require_active_lease_for_operation()
            try:
                async with self._pool.acquire() as connection:
                    return await record_operation_observation(
                        connection,
                        order_id=self.order_id,
                        operation_key=operation_key,
                        expected_state=expected_state,
                        observation_state=observation_state,
                        evidence=evidence,
                        owner_id=self.owner_id,
                        generation=self.generation,
                    )
            except OperationLeaseLost as error:
                raise OrderLeaseOwnershipLost(
                    "provider observation rejected by the order lease fence"
                ) from error
            except (OrderLeaseOwnershipLost, OperationLedgerError):
                raise
            except Exception as error:
                # The provider side effect may already have succeeded. A
                # database/connection error does not prove lease loss and may
                # also hide a committed observation whose acknowledgement was
                # lost. Let the provider wrapper hand this to reconciliation.
                raise OrderLeasePersistenceUncertain(
                    "provider evidence persistence outcome is uncertain"
                ) from error

    def _require_active_lease_for_operation(self) -> None:
        if self._finalized or self._finalization_started:
            raise RuntimeError("provider operations are blocked after order finalization")
        if self._heartbeat is None or not self._heartbeat_active or self.lost:
            raise OrderLeaseOwnershipLost(
                "provider operation requires a live supervised order lease"
            )


    async def finalize(self, order) -> None:
        """Stop renewals, then CAS the terminal snapshot under this fence."""
        if self._finalized or self._finalization_started:
            raise RuntimeError("lease context is already finalized or finalizing")
        try:
            if not is_dataclass(order) or isinstance(order, type):
                raise TypeError("order must be a dataclass instance")
            if getattr(order, "order_id", None) != self.order_id:
                raise ValueError("order does not match this lease context")
            status = getattr(order, "status", None)
            if status not in TERMINAL_ORDER_STATUSES:
                raise ValueError("order must have a supported terminal status")
            if self._heartbeat is None:
                raise RuntimeError("heartbeat must be started before finalization")
        except (TypeError, ValueError, RuntimeError) as error:
            raise OrderLeaseFinalizationPreparationFailed(
                "terminal order finalization preflight failed; no database write was attempted"
            ) from error

        # Consume the one terminal-attempt right before the first await. This
        # serializes concurrent finalize() calls and prevents retries after an
        # ambiguous database exception or a rejected compare-and-set.
        self._finalization_started = True
        try:
            await self.stop_heartbeat()
        except OrderLeaseOwnershipLost:
            raise
        except asyncio.CancelledError:
            raise
        except Exception as error:
            raise OrderLeaseFinalizationPreparationFailed(
                "terminal order heartbeat shutdown failed; no database write was attempted"
            ) from error
        if self._heartbeat is not None and self._heartbeat.lost:
            raise OrderLeaseOwnershipLost("lease heartbeat lost ownership before finalization")

        try:
            payload = json.dumps(asdict(order), ensure_ascii=False, allow_nan=False)
        except Exception as error:
            raise OrderLeaseFinalizationPreparationFailed(
                "terminal order snapshot could not be serialized; no database write was attempted"
            ) from error

        try:
            async with self._write_lock:
                # Connection acquisition is part of the terminal persistence
                # attempt too: a failure here must not fall through to a generic
                # worker error handler after the one-shot finalization right is used.
                async with self._pool.acquire() as connection:
                    finalized = await finalize_order_lease(
                        connection,
                        order_id=self.order_id,
                        status=status,
                        payload=payload,
                        owner_id=self.owner_id,
                        generation=self.generation,
                    )
        except OrderLeaseOwnershipLost:
            raise
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # The terminal CAS may have committed even if its acknowledgement
            # was lost. Never retry it; let a new lease reconcile the row.
            raise OrderLeaseFinalizationUncertain(
                "terminal order lease finalization outcome is uncertain"
            ) from error
        if not finalized:
            raise OrderLeaseOwnershipLost(
                f"order #{self.order_id} terminal transition was rejected by the lease fence"
            )
        self._finalized = True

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
