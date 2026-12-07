"""PostgreSQL coordination helpers for the single Grox runtime."""

import asyncio

from shutdown_control import wait_or_shutdown


# Stable advisory-lock key scoped to the Grox production runtime.
GROX_INSTANCE_LOCK_ID = 0x47524F585F4D4149


async def acquire_advisory_lock(
    connection,
    lock_id: int,
    shutdown_event: asyncio.Event,
    poll_interval: float = 5.0,
) -> bool:
    """Wait until this process owns the session-level PostgreSQL advisory lock."""
    while not shutdown_event.is_set():
        acquired = await connection.fetchval(
            "SELECT pg_try_advisory_lock($1::bigint)",
            lock_id,
        )
        if acquired:
            return True
        if await wait_or_shutdown(shutdown_event, poll_interval):
            return False
    return False


async def ensure_order_id_sequence(connection) -> None:
    """Migrate existing order IDs to an atomic PostgreSQL sequence."""
    await connection.execute(
        "CREATE SEQUENCE IF NOT EXISTS public.grox_orders_order_id_seq"
    )
    await connection.execute(
        """
        ALTER TABLE public.grox_orders
        ALTER COLUMN order_id
        SET DEFAULT nextval('public.grox_orders_order_id_seq'::regclass)
        """
    )
    await connection.execute(
        """
        ALTER SEQUENCE public.grox_orders_order_id_seq
        OWNED BY public.grox_orders.order_id
        """
    )
    await connection.fetchval(
        """
        SELECT setval(
            'public.grox_orders_order_id_seq'::regclass,
            GREATEST(
                COALESCE((SELECT MAX(order_id) FROM public.grox_orders), 1000),
                1000
            ),
            true
        )
        """
    )


async def allocate_order_id(pool) -> int:
    """Allocate a unique order ID atomically in PostgreSQL."""
    if pool is None:
        raise RuntimeError("Grox database is not initialized.")
    value = await pool.fetchval(
        "SELECT nextval('public.grox_orders_order_id_seq'::regclass)"
    )
    return int(value)
