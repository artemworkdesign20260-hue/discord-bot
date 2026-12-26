"""Order-model adapter for lease-fenced active snapshot persistence.

The caller owns connection acquisition and worker lifecycle. This module does
not fall back to legacy save_order(): a stale or expired lease is an error.
"""
from __future__ import annotations

import json
from dataclasses import asdict, is_dataclass
from uuid import UUID

from order_leases import save_active_order_snapshot


class OrderLeasePersistenceUncertain(RuntimeError):
    """A lease-fenced database write failed without proving whether it committed."""


class OrderLeaseFinalizationUncertain(OrderLeasePersistenceUncertain):
    """The terminal order CAS may have committed, but its outcome was not confirmed."""


class OrderLeaseFinalizationPreparationFailed(RuntimeError):
    """The terminal snapshot could not be prepared; no terminal DB write was attempted."""


class OrderLeaseOwnershipLost(RuntimeError):
    """Raised when an active snapshot is rejected by the lease fence."""


async def persist_active_order_snapshot(
    connection,
    order,
    *,
    owner_id: UUID,
    generation: int,
) -> None:
    """Persist a dataclass Order only under its exact live lease.

    Raises TypeError/ValueError for malformed input and
    OrderLeaseOwnershipLost when PostgreSQL reports that ownership is stale,
    expired, or the row is no longer active.
    """
    if not is_dataclass(order) or isinstance(order, type):
        raise TypeError("order must be a dataclass instance")
    if not isinstance(owner_id, UUID):
        raise TypeError("owner_id must be a uuid.UUID")
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
        raise ValueError("generation must be a positive integer")

    snapshot = asdict(order)
    required = ("order_id", "discord_message_id", "client_id", "status")
    missing = [field for field in required if field not in snapshot]
    if missing:
        raise ValueError(f"order is missing required fields: {', '.join(missing)}")

    try:
        payload = json.dumps(snapshot, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise ValueError("order snapshot is not valid JSON") from error

    saved = await save_active_order_snapshot(
        connection,
        order_id=snapshot["order_id"],
        discord_message_id=snapshot["discord_message_id"],
        client_id=snapshot["client_id"],
        status=snapshot["status"],
        payload=payload,
        owner_id=owner_id,
        generation=generation,
    )
    if not saved:
        raise OrderLeaseOwnershipLost(
            f"active order #{snapshot['order_id']} was not saved: lease ownership was not confirmed"
        )
