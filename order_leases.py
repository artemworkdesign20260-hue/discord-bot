"""Fenced PostgreSQL leases used by Grox's Discord order workers.

OrderLeaseContext owns claim/renew/finalize lifecycle; OrderLeaseWriter routes
active snapshots and terminal transitions through these database fences.
"""
from __future__ import annotations

import uuid


ACTIVE_ORDER_STATUSES = ("WAITING_TZ", "IN_PROGRESS")


class UnresolvedOrderOperations(RuntimeError):
    """Terminal finalization is blocked by provider work without a final outcome."""



def _validate_lease_arguments(order_id: int, owner_id: uuid.UUID, lease_seconds: int) -> None:
    if isinstance(order_id, bool) or not isinstance(order_id, int) or order_id <= 0:
        raise ValueError("order_id must be a positive integer")
    if not isinstance(owner_id, uuid.UUID):
        raise TypeError("owner_id must be a uuid.UUID")
    if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int):
        raise TypeError("lease_seconds must be an integer")
    if not 5 <= lease_seconds <= 3600:
        raise ValueError("lease_seconds must be between 5 and 3600 seconds")


async def claim_order_lease(
    connection,
    *,
    order_id: int,
    owner_id: uuid.UUID,
    lease_seconds: int = 90,
) -> int | None:
    """Atomically claim an unowned/expired active order and return its fence.

    A missing return value means another worker owns the live lease, the row
    has malformed fencing state, or the order is not active. PostgreSQL time
    is authoritative.
    """
    _validate_lease_arguments(order_id, owner_id, lease_seconds)
    generation = await connection.fetchval(
        """
        UPDATE public.grox_orders
        SET lease_owner = $2,
            lease_generation = lease_generation + 1,
            lease_expires_at = clock_timestamp() + ($3 * INTERVAL '1 second')
        WHERE order_id = $1
          AND status IN ('WAITING_TZ', 'IN_PROGRESS')
          AND lease_generation >= 0
          AND (
              (lease_owner IS NULL AND lease_expires_at IS NULL)
              OR (lease_owner IS NOT NULL AND lease_expires_at <= clock_timestamp())
          )
        RETURNING lease_generation
        """,
        order_id,
        owner_id,
        lease_seconds,
    )
    return int(generation) if generation is not None else None


async def renew_order_lease(
    connection,
    *,
    order_id: int,
    owner_id: uuid.UUID,
    generation: int,
    lease_seconds: int = 90,
) -> bool:
    """Renew only a still-live lease held by the exact fencing generation."""
    _validate_lease_arguments(order_id, owner_id, lease_seconds)
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
        raise ValueError("generation must be a positive integer")
    renewed = await connection.fetchval(
        """
        UPDATE public.grox_orders
        SET lease_expires_at = clock_timestamp() + ($4 * INTERVAL '1 second')
        WHERE order_id = $1
          AND lease_owner = $2
          AND lease_generation = $3
          AND lease_expires_at > clock_timestamp()
          AND status IN ('WAITING_TZ', 'IN_PROGRESS')
        RETURNING order_id
        """,
        order_id,
        owner_id,
        generation,
        lease_seconds,
    )
    return renewed is not None


async def release_order_lease(
    connection,
    *,
    order_id: int,
    owner_id: uuid.UUID,
    generation: int,
) -> bool:
    """Release only a still-live lease held by this exact generation."""
    if isinstance(order_id, bool) or not isinstance(order_id, int) or order_id <= 0:
        raise ValueError("order_id must be a positive integer")
    if not isinstance(owner_id, uuid.UUID):
        raise TypeError("owner_id must be a uuid.UUID")
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
        raise ValueError("generation must be a positive integer")
    released = await connection.fetchval(
        """
        UPDATE public.grox_orders
        SET lease_owner = NULL,
            lease_expires_at = NULL
        WHERE order_id = $1
          AND lease_owner = $2
          AND lease_generation = $3
          AND lease_expires_at > clock_timestamp()
        RETURNING order_id
        """,
        order_id,
        owner_id,
        generation,
    )
    return released is not None


async def save_active_order_snapshot(
    connection,
    *,
    order_id: int,
    discord_message_id: int,
    client_id: int,
    status: str,
    payload: str,
    owner_id: uuid.UUID,
    generation: int,
) -> bool:
    """Persist an active snapshot only while its owner/fence remains valid.

    Terminal transitions deliberately stay outside this helper and need their
    own compare-and-set transition after external effects are reconciled.
    """
    if status not in ACTIVE_ORDER_STATUSES:
        raise ValueError("only active order statuses may use a lease-fenced save")
    if isinstance(order_id, bool) or not isinstance(order_id, int) or order_id <= 0:
        raise ValueError("order_id must be a positive integer")
    if isinstance(owner_id, uuid.UUID) is False:
        raise TypeError("owner_id must be a uuid.UUID")
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
        raise ValueError("generation must be a positive integer")
    updated = await connection.fetchval(
        """
        UPDATE public.grox_orders
        SET discord_message_id = $2,
            client_id = $3,
            status = $4,
            payload = $5::jsonb,
            updated_at = NOW()
        WHERE order_id = $1
          AND lease_owner = $6
          AND lease_generation = $7
          AND lease_expires_at > clock_timestamp()
          AND status IN ('WAITING_TZ', 'IN_PROGRESS')
        RETURNING order_id
        """,
        order_id,
        discord_message_id,
        client_id,
        status,
        payload,
        owner_id,
        generation,
    )
    return updated is not None


TERMINAL_ORDER_STATUSES = frozenset({
    "COMPLETED",
    "ERROR",
    "EXPIRED",
    "CANCELLED",
    "QA_FAILED",
    "UNSUPPORTED",
    "INTERRUPTED",
})


async def finalize_order_lease(
    connection,
    *,
    order_id: int,
    status: str,
    payload: str,
    owner_id: uuid.UUID,
    generation: int,
) -> bool:
    """Finalize only after fencing the order and draining required operations.

    Lock ordering is order row first, then operation rows, matching every
    operation-ledger writer. The separate unresolved-operation query runs
    after the parent-row lock is acquired, so READ COMMITTED observes any
    ledger transaction that committed while this finalizer waited.
    """
    if status not in TERMINAL_ORDER_STATUSES:
        raise ValueError("status must be a supported terminal order status")
    if isinstance(order_id, bool) or not isinstance(order_id, int) or order_id <= 0:
        raise ValueError("order_id must be a positive integer")
    if not isinstance(owner_id, uuid.UUID):
        raise TypeError("owner_id must be a uuid.UUID")
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
        raise ValueError("generation must be a positive integer")

    async with connection.transaction():
        isolation = await connection.fetchval("SHOW transaction_isolation")
        if isolation != "read committed":
            raise RuntimeError(
                "lease finalization requires READ COMMITTED transaction isolation"
            )
        live_order = await connection.fetchrow(
            """
            SELECT order_id
            FROM public.grox_orders
            WHERE order_id = $1
              AND lease_owner = $2
              AND lease_generation = $3
              AND lease_expires_at > clock_timestamp()
              AND status IN ('WAITING_TZ', 'IN_PROGRESS')
            FOR UPDATE
            """,
            order_id,
            owner_id,
            generation,
        )
        if live_order is None:
            return False

        unresolved = await connection.fetchval(
            """
            SELECT EXISTS (
                SELECT 1
                FROM public.grox_order_operations
                WHERE order_id = $1
                  AND state IN ('SUBMISSION_POSSIBLE', 'OUTCOME_UNKNOWN')
            )
            """,
            order_id,
        )
        if unresolved:
            raise UnresolvedOrderOperations(
                f"order #{order_id} has provider operations without a final outcome"
            )

        finalized = await connection.fetchval(
            """
            UPDATE public.grox_orders
            SET status = $2,
                payload = $3::jsonb,
                updated_at = clock_timestamp(),
                lease_owner = NULL,
                lease_expires_at = NULL
            WHERE order_id = $1
              AND lease_owner = $4
              AND lease_generation = $5
              AND lease_expires_at > clock_timestamp()
              AND status IN ('WAITING_TZ', 'IN_PROGRESS')
            RETURNING order_id
            """,
            order_id,
            status,
            payload,
            owner_id,
            generation,
        )
        return finalized is not None
