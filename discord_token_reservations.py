"""Lease-fenced Discord token reservations.

The order row is locked before checking the live lease. This serializes token
reservation with lease takeover; the expiry predicate is evaluated again by
the INSERT statement using PostgreSQL wall-clock time.
"""
from __future__ import annotations

import hashlib
import uuid

from order_lease_persistence import OrderLeaseOwnershipLost


async def reserve_discord_token_under_lease(
    connection,
    *,
    order_id: int,
    token: str,
    bot_id: str,
    lease_context,
) -> tuple[bool, str]:
    """Atomically reserve token/application identity under one live lease."""
    if isinstance(order_id, bool) or not isinstance(order_id, int) or order_id <= 0:
        raise ValueError("order_id must be a positive integer")
    if not isinstance(token, str) or len(token) < 30:
        raise ValueError("Discord token is missing or has an invalid format")
    if not isinstance(bot_id, str) or not bot_id.isdigit() or not 17 <= len(bot_id) <= 20:
        raise ValueError("Discord application ID is missing or has an invalid format")
    if (
        lease_context is None
        or getattr(lease_context, "order_id", None) != order_id
        or not isinstance(getattr(lease_context, "owner_id", None), uuid.UUID)
        or isinstance(getattr(lease_context, "generation", None), bool)
        or not isinstance(getattr(lease_context, "generation", None), int)
        or getattr(lease_context, "generation", 0) < 1
    ):
        raise ValueError("a matching order lease identity is required")

    fingerprint = hashlib.sha256(token.encode("utf-8")).hexdigest()
    owner_id = lease_context.owner_id
    generation = lease_context.generation

    async with connection.transaction():
        # Lock first, then inspect wall-clock expiry in a later statement.
        # This avoids accepting a predicate evaluated before a lock wait.
        locked_order_id = await connection.fetchval(
            """
            SELECT order_id
            FROM public.grox_orders
            WHERE order_id = $1
            FOR UPDATE
            """,
            order_id,
        )
        if locked_order_id is None:
            raise OrderLeaseOwnershipLost(
                "Discord token reservation rejected because the order row is missing"
            )

        live = await connection.fetchval(
            """
            SELECT 1
            FROM public.grox_orders
            WHERE order_id = $1
              AND lease_owner = $2
              AND lease_generation = $3
              AND lease_expires_at > clock_timestamp()
              AND status IN ('WAITING_TZ', 'IN_PROGRESS')
            """,
            order_id,
            owner_id,
            generation,
        )
        if live is None:
            raise OrderLeaseOwnershipLost(
                "Discord token reservation rejected because the live order lease was lost"
            )

        inserted = await connection.fetchval(
            """
            INSERT INTO public.grox_discord_token_reservations
                (token_fingerprint, order_id, bot_id)
            SELECT $1, orders.order_id, $3
            FROM public.grox_orders AS orders
            WHERE orders.order_id = $2
              AND orders.lease_owner = $4
              AND orders.lease_generation = $5
              AND orders.lease_expires_at > clock_timestamp()
              AND orders.status IN ('WAITING_TZ', 'IN_PROGRESS')
            ON CONFLICT DO NOTHING
            RETURNING token_fingerprint
            """,
            fingerprint,
            order_id,
            bot_id,
            owner_id,
            generation,
        )
        if inserted is not None:
            still_live_after_insert = await connection.fetchval(
                """
                SELECT 1
                FROM public.grox_orders
                WHERE order_id = $1
                  AND lease_owner = $2
                  AND lease_generation = $3
                  AND lease_expires_at > clock_timestamp()
                  AND status IN ('WAITING_TZ', 'IN_PROGRESS')
                """,
                order_id,
                owner_id,
                generation,
            )
            if still_live_after_insert is None:
                raise OrderLeaseOwnershipLost(
                    "Discord token reservation rejected because the live order lease expired during the transaction"
                )
            return True, fingerprint

        # Distinguish a uniqueness conflict from expiry during the transaction.
        still_live = await connection.fetchval(
            """
            SELECT 1
            FROM public.grox_orders
            WHERE order_id = $1
              AND lease_owner = $2
              AND lease_generation = $3
              AND lease_expires_at > clock_timestamp()
              AND status IN ('WAITING_TZ', 'IN_PROGRESS')
            """,
            order_id,
            owner_id,
            generation,
        )
        if still_live is None:
            raise OrderLeaseOwnershipLost(
                "Discord token reservation rejected because the live order lease expired"
            )

        # A conflict is permanent for this deployment attempt. Reusing the
        # token or application identity could start a second Discord Gateway.
        return False, fingerprint


async def release_discord_token_under_lease(
    connection,
    *,
    order_id: int,
    token: str,
    lease_context,
) -> bool:
    """Release one reservation only while its exact lease remains live.

    The parent order row is locked before checking expiry. This makes lease
    takeover serialize with release, while fresh wall-clock predicates before
    and after DELETE ensure a reservation is not removed after lease expiry.
    """
    if isinstance(order_id, bool) or not isinstance(order_id, int) or order_id <= 0:
        raise ValueError("order_id must be a positive integer")
    if not isinstance(token, str) or len(token) < 30:
        raise ValueError("Discord token is missing or has an invalid format")
    owner_id = getattr(lease_context, "owner_id", None)
    generation = getattr(lease_context, "generation", None)
    if (
        lease_context is None
        or getattr(lease_context, "order_id", None) != order_id
        or not isinstance(owner_id, uuid.UUID)
        or isinstance(generation, bool)
        or not isinstance(generation, int)
        or generation < 1
    ):
        raise ValueError("a matching order lease identity is required")

    fingerprint = hashlib.sha256(token.encode("utf-8")).hexdigest()
    async with connection.transaction():
        locked_order_id = await connection.fetchval(
            """
            SELECT order_id
            FROM public.grox_orders
            WHERE order_id = $1
            FOR UPDATE
            """,
            order_id,
        )
        if locked_order_id is None:
            raise OrderLeaseOwnershipLost(
                "Discord token release rejected because the order row is missing"
            )

        live = await connection.fetchval(
            """
            SELECT 1
            FROM public.grox_orders
            WHERE order_id = $1
              AND lease_owner = $2
              AND lease_generation = $3
              AND lease_expires_at > clock_timestamp()
              AND status IN ('WAITING_TZ', 'IN_PROGRESS')
            """,
            order_id,
            owner_id,
            generation,
        )
        if live is None:
            raise OrderLeaseOwnershipLost(
                "Discord token release rejected because the live order lease was lost"
            )

        released = await connection.fetchval(
            """
            DELETE FROM public.grox_discord_token_reservations AS reservation
            USING public.grox_orders AS orders
            WHERE reservation.token_fingerprint = $1
              AND reservation.order_id = $2
              AND orders.order_id = reservation.order_id
              AND orders.lease_owner = $3
              AND orders.lease_generation = $4
              AND orders.lease_expires_at > clock_timestamp()
              AND orders.status IN ('WAITING_TZ', 'IN_PROGRESS')
            RETURNING reservation.token_fingerprint
            """,
            fingerprint,
            order_id,
            owner_id,
            generation,
        )

        still_live = await connection.fetchval(
            """
            SELECT 1
            FROM public.grox_orders
            WHERE order_id = $1
              AND lease_owner = $2
              AND lease_generation = $3
              AND lease_expires_at > clock_timestamp()
              AND status IN ('WAITING_TZ', 'IN_PROGRESS')
            """,
            order_id,
            owner_id,
            generation,
        )
        if still_live is None:
            raise OrderLeaseOwnershipLost(
                "Discord token release rejected because the live order lease expired during the transaction"
            )
        return released == fingerprint
