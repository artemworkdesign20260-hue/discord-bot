"""Shutdown-aware waits for long retry delays."""

import asyncio
import math


async def wait_or_shutdown(event: asyncio.Event, delay: float) -> bool:
    """Wait in bounded chunks so huge provider delays remain cancellable."""
    if event.is_set():
        return True

    if delay <= 0:
        return event.is_set()

    if delay <= 300:
        try:
            await asyncio.wait_for(event.wait(), timeout=float(delay))
        except asyncio.TimeoutError:
            return False
        return True

    # Keep the remaining duration as an integer. Repeated float subtraction
    # loses precision for very large Retry-After values and may never progress.
    remaining = math.ceil(delay)
    while remaining > 0:
        if event.is_set():
            return True
        chunk = min(remaining, 300)
        try:
            await asyncio.wait_for(event.wait(), timeout=chunk)
        except asyncio.TimeoutError:
            remaining -= chunk
        else:
            return True
    return event.is_set()
