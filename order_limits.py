"""Synchronous in-memory order-slot reservation helpers.

These functions contain no awaits so one Discord event-loop callback can
reserve capacity before another callback checks the same user's limit.
"""


def reserve_order_slot(
    message_id: int,
    client_id: int,
    active_orders: set[int],
    active_clients: dict[int, int],
    limit: int,
) -> str:
    """Return reserved, duplicate, or limit without yielding to another task."""
    if message_id in active_orders:
        return "duplicate"
    if active_clients.get(client_id, 0) >= max(1, limit):
        return "limit"
    active_orders.add(message_id)
    active_clients[client_id] = active_clients.get(client_id, 0) + 1
    return "reserved"


def release_order_slot(
    message_id: int,
    client_id: int,
    active_orders: set[int],
    active_clients: dict[int, int],
) -> None:
    """Release one order reservation safely; repeated calls are harmless."""
    if message_id not in active_orders:
        return
    active_orders.remove(message_id)
    remaining = active_clients.get(client_id, 0) - 1
    if remaining > 0:
        active_clients[client_id] = remaining
    else:
        active_clients.pop(client_id, None)
