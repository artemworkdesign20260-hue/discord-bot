"""Bounded retry policy for Discord application-command synchronization."""

import asyncio
import inspect
import json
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


def _normalize_command_value(value, *, key=None):
    """Remove discord.py's serialization-only empty/default option fields."""
    if isinstance(value, dict):
        normalized = {}
        for child_key, child_value in value.items():
            if child_value is None or child_value == []:
                continue
            if child_key == "autocomplete" and child_value is False:
                continue
            normalized[child_key] = _normalize_command_value(
                child_value,
                key=child_key,
            )
        return normalized
    if isinstance(value, list):
        return [_normalize_command_value(item) for item in value]
    return value


def _command_sync_payload(command, *, tree=None) -> str:
    """Serialize stable command fields shared by local and Discord models."""
    to_dict = getattr(command, "to_dict", None)
    if not callable(to_dict):
        raise RuntimeError("Application command has no serializable metadata")
    payload = to_dict(tree) if tree is not None else to_dict()
    if not isinstance(payload, dict):
        raise RuntimeError("Application command metadata is not an object")
    stable_fields = (
        "name", "description", "type", "options",
        "contexts", "integration_types", "nsfw",
        "default_member_permissions", "dm_permission",
    )
    normalized = _normalize_command_value({
        key: payload[key] for key in stable_fields if key in payload
    })
    # discord.py's remote AppCommand.to_dict() omits several attributes that
    # are still present on the model; include them so permission/safety drift
    # cannot be hidden by that serialization difference.
    for field in ("nsfw", "dm_permission", "default_member_permissions"):
        if field not in normalized and hasattr(command, field):
            value = getattr(command, field)
            if value is None:
                continue
            if field == "default_member_permissions":
                value = getattr(value, "value", value)
            normalized[field] = value
    if not isinstance(normalized.get("name"), str) or not normalized["name"]:
        raise RuntimeError("Application command has an invalid name")
    if not isinstance(normalized.get("type"), int):
        raise RuntimeError("Application command has an invalid type")
    if "options" in normalized and not isinstance(normalized["options"], list):
        raise RuntimeError("Application command options are invalid")
    return json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def validate_application_command_sync(expected_commands, synced_commands, *, tree) -> int:
    """Fail closed unless Discord confirms the full stable command metadata."""
    expected = [
        _command_sync_payload(command, tree=tree)
        for command in expected_commands
    ]
    synced = [
        _command_sync_payload(command)
        for command in synced_commands
    ]
    if not expected:
        raise RuntimeError("No valid local application commands are registered")
    if sorted(expected) != sorted(synced):
        raise RuntimeError("Discord application command metadata mismatch")
    return len(synced)
