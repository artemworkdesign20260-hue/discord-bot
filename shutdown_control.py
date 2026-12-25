"""Shutdown-aware waits for long retry delays."""

import asyncio
import math
from decimal import Decimal, InvalidOperation, ROUND_CEILING


MAX_AUTOMATIC_RETRY_WAIT_SECONDS = 10 * 365 * 24 * 60 * 60
RETRY_WAIT_CHUNK_SECONDS = 300


async def wait_or_shutdown(event: asyncio.Event, delay: float) -> bool:
    """Wait in bounded chunks; extreme finite delays park until shutdown."""
    if event.is_set():
        return True

    try:
        remaining = Decimal(str(delay))
    except (TypeError, ValueError, InvalidOperation):
        raise ValueError("retry delay must be a finite number") from None

    if not remaining.is_finite():
        raise ValueError("retry delay must be finite")
    if remaining <= 0:
        return event.is_set()

    # A delay beyond ten years is not operationally actionable. Never cap it
    # and retry early; park cancellably instead of constructing a huge integer
    # or spending an impractical number of 300-second loop iterations.
    if remaining > MAX_AUTOMATIC_RETRY_WAIT_SECONDS:
        await event.wait()
        return True

    whole_seconds = int(remaining.to_integral_value(rounding=ROUND_CEILING))
    while whole_seconds > 0:
        if event.is_set():
            return True
        chunk = min(whole_seconds, RETRY_WAIT_CHUNK_SECONDS)
        try:
            await asyncio.wait_for(event.wait(), timeout=float(chunk))
        except asyncio.TimeoutError:
            whole_seconds -= chunk
        else:
            return True
    return event.is_set()


async def wait_for_retry_delay(delay: float) -> None:
    """Wait for a retry delay in cancellable chunks without a shutdown event."""
    await wait_or_shutdown(asyncio.Event(), delay)
