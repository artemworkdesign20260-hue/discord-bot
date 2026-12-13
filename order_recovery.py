"""Small, side-effect-free helpers for durable order interruption metadata."""

TERMINAL_ORDER_STATUSES = frozenset({
    "COMPLETED",
    "ERROR",
    "EXPIRED",
    "CANCELLED",
    "QA_FAILED",
    "UNSUPPORTED",
    "INTERRUPTED",
})


def mark_order_interrupted(order, stage: str) -> bool:
    """Record why an active order stopped; never rewrite a terminal result."""
    previous_status = getattr(order, "status", None)
    if previous_status in TERMINAL_ORDER_STATUSES:
        return False

    order.interrupted_from_status = previous_status
    order.status = "INTERRUPTED"
    order.error_type = "ProcessInterrupted"
    saved_stage = getattr(order, "processing_stage", None)
    order.error_stage = (saved_stage or stage or "unknown")[:120]
    return True
