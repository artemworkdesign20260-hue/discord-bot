"""Shutdown-aware waits for long retry delays."""

import asyncio


async def wait_or_shutdown(event: asyncio.Event, delay: float) -> bool:
    """Wait for a delay, returning True immediately when shutdown is requested."""
    if event.is_set():
        return True

    timeout = max(0.0, float(delay))
    if timeout == 0:
        return event.is_set()

    try:
        await asyncio.wait_for(event.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        return False
    return True
