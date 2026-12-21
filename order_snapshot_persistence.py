"""Legacy order snapshot UPSERT with an observable PostgreSQL result.

This adapter deliberately does not infer why the terminal-row guard rejected
an update. Callers must not treat a rejected write as a successful no-op
without a separate, identity-checked lifecycle decision.
"""
from __future__ import annotations

from enum import Enum


class LegacySnapshotWriteResult(str, Enum):
    INSERTED_OR_UPDATED = "inserted_or_updated"
    TERMINAL_GUARD_REJECTED = "terminal_guard_rejected"


LEGACY_ORDER_SNAPSHOT_UPSERT_SQL = """
    INSERT INTO grox_orders (
        order_id, discord_message_id, client_id, status, payload, updated_at
    )
    VALUES ($1, $2, $3, $4, $5::jsonb, NOW())
    ON CONFLICT (order_id) DO UPDATE SET
        discord_message_id = EXCLUDED.discord_message_id,
        client_id = EXCLUDED.client_id,
        status = EXCLUDED.status,
        payload = EXCLUDED.payload,
        updated_at = NOW()
    WHERE grox_orders.status NOT IN (
        'INTERRUPTED',
        'DEPLOYMENT_RECOVERED',
        'COMPLETED',
        'ERROR',
        'EXPIRED',
        'CANCELLED',
        'QA_FAILED',
        'UNSUPPORTED'
    )
"""


async def persist_legacy_order_snapshot(
    connection,
    *,
    order_id: int,
    discord_message_id: int,
    client_id: int,
    status: str,
    payload: str,
) -> LegacySnapshotWriteResult:
    """Execute the production legacy UPSERT and expose its command-tag result."""
    command_tag = await connection.execute(
        LEGACY_ORDER_SNAPSHOT_UPSERT_SQL,
        order_id,
        discord_message_id,
        client_id,
        status,
        payload,
    )
    if command_tag == "INSERT 0 1":
        return LegacySnapshotWriteResult.INSERTED_OR_UPDATED
    if command_tag == "INSERT 0 0":
        return LegacySnapshotWriteResult.TERMINAL_GUARD_REJECTED
    raise UnexpectedOrderSnapshotCommandTag(
        "Unexpected PostgreSQL command tag for order snapshot UPSERT: "
        f"{command_tag!r}"
    )


class UnexpectedOrderSnapshotCommandTag(RuntimeError):
    """Raised when PostgreSQL returns an unrecognized UPSERT command tag."""


class OrderSnapshotWriteRejected(RuntimeError):
    """Raised when a required order snapshot was blocked by the terminal guard."""


def require_order_snapshot_saved(result: LegacySnapshotWriteResult) -> None:
    """Fail closed at boundaries where persistence must precede an external effect."""
    if result is LegacySnapshotWriteResult.TERMINAL_GUARD_REJECTED:
        raise OrderSnapshotWriteRejected(
            "Order snapshot was rejected by the terminal-status guard."
        )
    if result is not LegacySnapshotWriteResult.INSERTED_OR_UPDATED:
        raise TypeError(f"Unexpected order snapshot result: {result!r}")
