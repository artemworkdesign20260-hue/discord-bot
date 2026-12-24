"""Single-owner persistence adapter for one Discord order worker."""
from __future__ import annotations

import asyncio

from order_leases import ACTIVE_ORDER_STATUSES, TERMINAL_ORDER_STATUSES


class OrderLeaseWriter:
    """Route active snapshots and one terminal transition through a lease context.

    Repeated persistence of the same terminal state is an idempotent no-op.
    Changing a terminal state after its compare-and-set is forbidden.
    """

    def __init__(self, lease_context) -> None:
        if lease_context is None:
            raise TypeError("lease_context is required")
        self._lease_context = lease_context
        self._terminal_status: str | None = None
        self._finalization_attempted = False
        self._save_lock = asyncio.Lock()

    @property
    def terminal_status(self) -> str | None:
        return self._terminal_status


    async def reserve_pre_render_token_reservation(
        self, *, order_id: int, token_fingerprint: str, bot_id: str
    ) -> bool:
        """Reserve a Discord identity through this worker's exact lease."""
        if order_id != getattr(self._lease_context, "order_id", None):
            raise ValueError("order does not match this lease writer")
        if self._terminal_status is not None or self._finalization_attempted:
            raise RuntimeError("cannot reserve a token after finalization")
        return await self._lease_context.reserve_pre_render_token_reservation(
            token_fingerprint,
            bot_id,
        )


    async def release_pre_render_token_reservation(
        self, *, order_id: int, token_fingerprint: str
    ) -> bool:
        """Release a pre-Render reservation through this worker's exact lease."""
        if order_id != getattr(self._lease_context, "order_id", None):
            raise ValueError("order does not match this lease writer")
        if self._terminal_status is not None or self._finalization_attempted:
            raise RuntimeError("cannot release a token reservation after finalization")
        return await self._lease_context.release_pre_render_token_reservation(
            token_fingerprint
        )


    async def get_provider_operation(self, *, order_id: int, operation_key: str):
        if order_id != getattr(self._lease_context, "order_id", None):
            raise ValueError("provider operation order does not match this lease writer")
        if self._terminal_status is not None or self._finalization_attempted:
            raise RuntimeError("provider operation reads are blocked after finalization")
        return await self._lease_context.get_provider_operation(operation_key)

    async def plan_provider_operation(self, *, order_id: int, **operation):
        if order_id != getattr(self._lease_context, "order_id", None):
            raise ValueError("provider operation order does not match this lease writer")
        if self._terminal_status is not None or self._finalization_attempted:
            raise RuntimeError("provider operations are blocked after finalization")
        return await self._lease_context.plan_provider_operation(**operation)

    async def authorize_provider_operation(self, *, order_id: int, operation_key: str):
        if order_id != getattr(self._lease_context, "order_id", None):
            raise ValueError("provider operation order does not match this lease writer")
        if self._terminal_status is not None or self._finalization_attempted:
            raise RuntimeError("provider operations are blocked after finalization")
        return await self._lease_context.authorize_provider_operation(
            operation_key=operation_key
        )

    async def observe_provider_operation(
        self,
        *,
        order_id: int,
        operation_key: str,
        expected_state: str,
        observation_state: str,
        evidence: dict,
    ):
        if order_id != getattr(self._lease_context, "order_id", None):
            raise ValueError("provider operation order does not match this lease writer")
        if self._terminal_status is not None or self._finalization_attempted:
            raise RuntimeError("provider operations are blocked after finalization")
        return await self._lease_context.observe_provider_operation(
            operation_key=operation_key,
            expected_state=expected_state,
            observation_state=observation_state,
            evidence=evidence,
        )


    async def save(self, order) -> None:
        # Serialize snapshots and terminal CAS so an earlier active write
        # cannot complete after a terminal transition.
        async with self._save_lock:
            await self._save_locked(order)

    async def _save_locked(self, order) -> None:
        status = getattr(order, "status", None)
        if status in ACTIVE_ORDER_STATUSES:
            if self._terminal_status is not None or self._finalization_attempted:
                raise RuntimeError("cannot write an active snapshot after terminal finalization has started")
            await self._lease_context.save_active(order)
            return

        if status not in TERMINAL_ORDER_STATUSES:
            raise ValueError(f"unsupported order status for lease persistence: {status!r}")

        if self._terminal_status is not None:
            if status != self._terminal_status:
                raise RuntimeError(
                    "terminal order status cannot change after lease finalization "
                    f"({self._terminal_status} -> {status})"
                )
            return

        if self._finalization_attempted:
            raise RuntimeError(
                "terminal lease finalization was already attempted; outcome is not retryable"
            )

        # Consume the one-shot right before the first await. If the database
        # outcome is ambiguous, this adapter must never replay the terminal CAS.
        self._finalization_attempted = True
        await self._lease_context.finalize(order)
        self._terminal_status = status
