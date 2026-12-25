"""Bounded retry policy for Discord application-command synchronization."""

import asyncio
import inspect
from collections.abc import Awaitable, Callable
from typing import Any


TRANSIENT_DISCORD_HTTP_STATUSES = frozenset({429, 500, 502, 503, 504})


def _retry_delay(error: Exception, attempt: int) -> float:
    retry_after = getattr(error, "retry_after", None)
    if retry_after is None:
        response = getattr(error, "response", None)
        headers = getattr(response, "headers", {}) or {}
        retry_after = headers.get("Retry-After") or headers.get("retry-after")
    try:
        delay = float(retry_after) if retry_after is not None else float(2 ** attempt)
    except (TypeError, ValueError):
        delay = float(2 ** attempt)
    if delay < 0:
        delay = 0.0
    return min(delay, 15.0)


async def sync_application_commands_with_retry(
    sync: Callable[[], Awaitable[Any]],
    *,
    max_attempts: int = 3,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> Any:
    """Retry only known transient Discord HTTP failures; propagate all others."""
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1:
        raise ValueError("max_attempts must be a positive integer")

    for attempt in range(1, max_attempts + 1):
        try:
            result = sync()
            if inspect.isawaitable(result):
                return await result
            raise TypeError("Discord command sync callable must return an awaitable")
        except asyncio.CancelledError:
            raise
        except Exception as error:
            status = getattr(error, "status", None)
            if status not in TRANSIENT_DISCORD_HTTP_STATUSES or attempt >= max_attempts:
                raise
            await sleep(_retry_delay(error, attempt))

    raise RuntimeError("unreachable command synchronization retry state")


def validate_application_command_sync(expected_commands, synced_commands) -> int:
    """Fail closed unless Discord confirms every locally registered command."""
    expected_names = {
        getattr(command, "name", None)
        for command in expected_commands
    }
    synced_names = {
        getattr(command, "name", None)
        for command in synced_commands
    }
    if not expected_names or any(not isinstance(name, str) or not name for name in expected_names):
        raise RuntimeError("No valid local application commands are registered")
    if any(not isinstance(name, str) or not name for name in synced_names):
        raise RuntimeError("Discord returned an invalid application command list")
    if expected_names != synced_names:
        raise RuntimeError("Discord application command registration mismatch")
    return len(synced_names)
