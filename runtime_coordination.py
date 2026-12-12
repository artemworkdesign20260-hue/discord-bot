"""Atomic PostgreSQL order-ID allocation helpers."""

async def ensure_order_id_sequence(connection) -> None:
    """Create and safely synchronize the sequence with existing order rows."""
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

    sequence_state = await connection.fetchrow(
        "SELECT last_value, is_called FROM public.grox_orders_order_id_seq"
    )
    max_order_id = int(
        await connection.fetchval(
            "SELECT COALESCE(MAX(order_id), 1000) FROM public.grox_orders"
        )
        or 1000
    )
    last_value = int(sequence_state["last_value"])
    is_called = bool(sequence_state["is_called"])

    # Do not move an already-used sequence backwards: another process may
    # have allocated an ID that has not yet been persisted to grox_orders.
    if not is_called or last_value < max_order_id:
        await connection.fetchval(
            "SELECT setval('public.grox_orders_order_id_seq'::regclass, $1, true)",
            max_order_id,
        )


async def validate_order_id_sequence(connection) -> None:
    """Check the migrated sequence without requiring runtime ALTER privileges."""
    try:
        sequence_state = await connection.fetchrow(
            "SELECT last_value, is_called FROM public.grox_orders_order_id_seq"
        )
        max_order_id = int(
            await connection.fetchval(
                "SELECT COALESCE(MAX(order_id), 1000) FROM public.grox_orders"
            )
            or 1000
        )
    except Exception as error:
        raise RuntimeError(
            "Grox order-ID sequence is missing or inaccessible. "
            "Run migrations/001_grox_database.sql as the database owner."
        ) from error

    last_value = int(sequence_state["last_value"])
    is_called = bool(sequence_state["is_called"])
    if not is_called or last_value < max_order_id:
        raise RuntimeError(
            "Grox order-ID sequence is behind saved orders. "
            "Run migrations/001_grox_database.sql as the database owner."
        )


async def allocate_order_id(pool) -> int:
    """Allocate a unique order ID atomically in PostgreSQL."""
    if pool is None:
        raise RuntimeError("Grox database is not initialized.")
    value = await pool.fetchval(
        "SELECT nextval('public.grox_orders_order_id_seq'::regclass)"
    )
    return int(value)


async def insert_order_if_new(
    connection,
    *,
    order_id: int,
    discord_message_id: int,
    client_id: int,
    status: str,
    payload: str,
) -> bool:
    """Insert an order once per Discord message; return False for duplicate events."""
    inserted_id = await connection.fetchval(
        """
        INSERT INTO public.grox_orders (
            order_id, discord_message_id, client_id, status, payload, updated_at
        )
        VALUES ($1, $2, $3, $4, $5::jsonb, NOW())
        ON CONFLICT (discord_message_id) DO NOTHING
        RETURNING order_id
        """,
        order_id,
        discord_message_id,
        client_id,
        status,
        payload,
    )
    return inserted_id is not None
