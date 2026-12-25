"""Shutdown-aware waits and cancellable sleeps for long retry delays."""

import asyncio
import math


_MAX_WAIT_CHUNK_SECONDS = 3600


def _normalize_delay(delay: float) -> int | float:
    """Keep long finite delays exact enough to split without float overflow."""
    if isinstance(delay, bool) or not isinstance(delay, (int, float)):
        raise TypeError("delay must be a finite number of seconds")
    if isinstance(delay, int):
        return max(0, delay)
    if not math.isfinite(delay):
        raise ValueError("delay must be finite")
    if delay <= _MAX_WAIT_CHUNK_SECONDS:
        return max(0.0, delay)
    # Converting a very large finite float to an integer once avoids the
    # loss of progress caused by repeatedly subtracting 3600 from that float.
    return math.ceil(delay)


async def sleep_in_chunks(delay: float) -> None:
    """Sleep for the full delay in bounded chunks; cancellation remains prompt."""
    remaining = _normalize_delay(delay)
    while remaining > 0:
        chunk = min(remaining, _MAX_WAIT_CHUNK_SECONDS)
        await asyncio.sleep(chunk)
        remaining -= chunk


async def wait_for_shutdown_request(event: asyncio.Event) -> None:
    """Pause indefinitely until an operator requests shutdown or restart."""
    await event.wait()


async def wait_or_shutdown(event: asyncio.Event, delay: float) -> bool:
    """Wait for the full delay, returning True immediately on shutdown."""
    if event.is_set():
        return True

    remaining = _normalize_delay(delay)
    while remaining > 0:
        chunk = min(remaining, _MAX_WAIT_CHUNK_SECONDS)
        try:
            await asyncio.wait_for(event.wait(), timeout=chunk)
        except asyncio.TimeoutError:
            remaining -= chunk
            continue
        return True
    return event.is_set()
