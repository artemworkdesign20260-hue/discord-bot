"""Fenced PostgreSQL leases used by Grox's Discord order workers.

OrderLeaseContext owns claim/renew/finalize lifecycle; OrderLeaseWriter routes
active snapshots and terminal transitions through these database fences.
"""
from __future__ import annotations

import re
import uuid


ACTIVE_ORDER_STATUSES = ("WAITING_TZ", "IN_PROGRESS")


def _validate_lease_arguments(order_id: int, owner_id: uuid.UUID, lease_seconds: int) -> None:
    if isinstance(order_id, bool) or not isinstance(order_id, int) or order_id <= 0:
        raise ValueError("order_id must be a positive integer")
    if not isinstance(owner_id, uuid.UUID):
        raise TypeError("owner_id must be a uuid.UUID")
    if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int):
        raise TypeError("lease_seconds must be an integer")
    if not 5 <= lease_seconds <= 3600:
        raise ValueError("lease_seconds must be between 5 and 3600 seconds")


async def prepare_order_for_resume(
    connection,
    *,
    order_id: int,
) -> bool:
    """Move an interrupted/unowned order back to IN_PROGRESS for a fresh lease.

    The caller must be an explicitly authorized recovery action. A live lease
    is never cleared, and a repeated call is allowed only while no worker owns
    the order.
    """
    if isinstance(order_id, bool) or not isinstance(order_id, int) or order_id <= 0:
        raise ValueError("order_id must be a positive integer")
    async with connection.transaction():
        row = await connection.fetchrow(
            """
            SELECT status, lease_owner, lease_expires_at
            FROM public.grox_orders
            WHERE order_id = $1
            FOR UPDATE
            """,
            order_id,
        )
        if row is None or row["status"] not in {"INTERRUPTED", "IN_PROGRESS", "DEPLOYMENT_RECOVERED"}:
            return False
        resumed = await connection.fetchval(
            """
            UPDATE public.grox_orders
            SET status = 'IN_PROGRESS',
                lease_owner = NULL,
                lease_expires_at = NULL,
                updated_at = clock_timestamp()
            WHERE order_id = $1
              AND status IN ('INTERRUPTED', 'IN_PROGRESS', 'DEPLOYMENT_RECOVERED')
              AND (
                  (lease_owner IS NULL AND lease_expires_at IS NULL)
                  OR (lease_owner IS NOT NULL AND lease_expires_at <= clock_timestamp())
              )
            RETURNING order_id
            """,
            order_id,
        )
        return resumed is not None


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


async def claim_resumable_order_lease(
    connection,
    *,
    order_id: int,
    owner_id: uuid.UUID,
    lease_seconds: int = 90,
    expected_status: str | None = None,
) -> int | None:
    """Atomically resume a recoverable order and claim its lease.

    When expected_status is supplied, the status check is part of the same
    UPDATE as the lease claim. Recovery callers can therefore avoid claiming
    a different resumable state after a separate preflight status read races.
    """
    _validate_lease_arguments(order_id, owner_id, lease_seconds)
    if expected_status not in {None, "INTERRUPTED", "IN_PROGRESS", "DEPLOYMENT_RECOVERED"}:
        raise ValueError("expected_status must be a supported resumable order status")
    generation = await connection.fetchval(
        """
        UPDATE public.grox_orders
        SET status = 'IN_PROGRESS',
            lease_owner = $2,
            lease_generation = lease_generation + 1,
            lease_expires_at = clock_timestamp() + ($3 * INTERVAL '1 second')
        WHERE order_id = $1
          AND status IN ('INTERRUPTED', 'IN_PROGRESS', 'DEPLOYMENT_RECOVERED')
          AND ($4::text IS NULL OR status = $4)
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
        expected_status,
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


async def reserve_pre_render_token_reservation(
    connection,
    *,
    order_id: int,
    token_fingerprint: str,
    bot_id: str,
    owner_id: uuid.UUID,
    generation: int,
) -> bool | None:
    """Reserve a Discord identity only while holding the exact live order fence.

    None means lease ownership could not be proven; False means another order
    or a different identity already owns the token, application, or order slot.
    """
    if isinstance(order_id, bool) or not isinstance(order_id, int) or order_id <= 0:
        raise ValueError("order_id must be a positive integer")
    if not isinstance(owner_id, uuid.UUID):
        raise TypeError("owner_id must be a uuid.UUID")
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
        raise ValueError("generation must be a positive integer")
    if not isinstance(token_fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", token_fingerprint):
        raise ValueError("token_fingerprint must be a SHA-256 hex digest")
    if not isinstance(bot_id, str) or not re.fullmatch(r"[0-9]{17,20}", bot_id):
        raise ValueError("bot_id must be a Discord application ID")

    async with connection.transaction():
        owned_order = await connection.fetchval(
            """
            SELECT order_id
            FROM public.grox_orders
            WHERE order_id = $1
              AND status IN ('WAITING_TZ', 'IN_PROGRESS')
              AND lease_owner = $2
              AND lease_generation = $3
              AND lease_expires_at > clock_timestamp()
            FOR UPDATE
            """,
            order_id,
            owner_id,
            generation,
        )
        if owned_order is None:
            return None

        inserted = await connection.fetchval(
            """
            INSERT INTO public.grox_discord_token_reservations
                (token_fingerprint, order_id, bot_id)
            VALUES ($1, $2, $3)
            ON CONFLICT DO NOTHING
            RETURNING token_fingerprint
            """,
            token_fingerprint,
            order_id,
            bot_id,
        )
        if inserted is not None:
            return True

        # A retry may reuse only the exact identity already held by this order.
        # Conflicts owned by another order intentionally resolve to False.
        existing = await connection.fetchrow(
            """
            SELECT token_fingerprint, bot_id
            FROM public.grox_discord_token_reservations
            WHERE order_id = $1
            FOR UPDATE
            """,
            order_id,
        )
        return (
            existing is not None
            and existing["token_fingerprint"] == token_fingerprint
            and existing["bot_id"] == bot_id
        )


async def release_pre_render_token_reservation(
    connection,
    *,
    order_id: int,
    token_fingerprint: str,
    owner_id: uuid.UUID,
    generation: int,
) -> bool | None:
    """Release a token reservation only under the exact live order fence.

    This helper is for failure paths proven to occur before Render submission,
    or for a provider response that explicitly proves no service was created.
    None means lease ownership could not be proven; False means the fenced
    owner was valid but the matching reservation did not exist.
    """
    if isinstance(order_id, bool) or not isinstance(order_id, int) or order_id <= 0:
        raise ValueError("order_id must be a positive integer")
    if not isinstance(owner_id, uuid.UUID):
        raise TypeError("owner_id must be a uuid.UUID")
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
        raise ValueError("generation must be a positive integer")
    if not isinstance(token_fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", token_fingerprint):
        raise ValueError("token_fingerprint must be a SHA-256 hex digest")

    async with connection.transaction():
        owned_order = await connection.fetchval(
            """
            SELECT order_id
            FROM public.grox_orders
            WHERE order_id = $1
              AND status IN ('WAITING_TZ', 'IN_PROGRESS')
              AND lease_owner = $2
              AND lease_generation = $3
              AND lease_expires_at > clock_timestamp()
            FOR UPDATE
            """,
            order_id,
            owner_id,
            generation,
        )
        if owned_order is None:
            return None

        deleted_order = await connection.fetchval(
            """
            DELETE FROM public.grox_discord_token_reservations
            WHERE order_id = $1 AND token_fingerprint = $2
            RETURNING order_id
            """,
            order_id,
            token_fingerprint,
        )
        return deleted_order is not None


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
    """Atomically finalize an active order held by the exact live lease.

    Ambiguous provider operations must remain recoverable. INTERRUPTED is the
    explicit recovery handoff and may be persisted with unresolved operations;
    other terminal states are rejected until every submission has a verified
    outcome. Parent-order locking serializes this check with ledger mutations.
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
        # Use the same parent-order-first lock order as every provider-ledger
        # helper. Read the operation state only after this lock is acquired so
        # a concurrent authorization/observation cannot race terminalization.
        lease_row = await connection.fetchrow(
            """
            SELECT lease_owner, lease_generation, lease_expires_at, status
            FROM public.grox_orders
            WHERE order_id = $1
            FOR UPDATE
            """,
            order_id,
        )
        if (
            lease_row is None
            or lease_row["lease_owner"] != owner_id
            or lease_row["lease_generation"] != generation
            or lease_row["status"] not in ACTIVE_ORDER_STATUSES
        ):
            return False

        lease_live = await connection.fetchval(
            "SELECT $1::timestamptz > clock_timestamp()",
            lease_row["lease_expires_at"],
        )
        if not lease_live:
            return False

        if status != "INTERRUPTED":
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
                return False

        finalized = await connection.fetchval(
            """
            UPDATE public.grox_orders
            SET status = $2,
                payload = $3::jsonb,
                updated_at = NOW(),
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
