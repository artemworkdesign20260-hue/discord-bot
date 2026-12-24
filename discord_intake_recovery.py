"""Read-only Discord intake history recovery."""
from __future__ import annotations

from dataclasses import dataclass


class DiscordIntakeRecoveryUnresolved(RuntimeError):
    """Thread history could not be inspected with exact identity."""


@dataclass(frozen=True)
class IntakeMessageLookup:
    message: object | None
    status: str
    reason: str = ""


def _positive_snowflake(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


async def find_next_client_message(
    thread,
    *,
    expected_thread_id: int,
    expected_parent_channel_id: int,
    client_id: int,
    after_message_id: int,
) -> IntakeMessageLookup:
    """Return earliest client-authored message after a durable cursor."""
    for name, value in (
        ("expected_thread_id", expected_thread_id),
        ("expected_parent_channel_id", expected_parent_channel_id),
        ("client_id", client_id),
        ("after_message_id", after_message_id),
    ):
        if not _positive_snowflake(value):
            return IntakeMessageLookup(None, "unresolved", f"invalid_{name}")

    if (
        getattr(thread, "id", None) != expected_thread_id
        or getattr(thread, "parent_id", None) != expected_parent_channel_id
    ):
        return IntakeMessageLookup(None, "unresolved", "thread_identity_mismatch")

    history = getattr(thread, "history", None)
    if not callable(history):
        return IntakeMessageLookup(None, "unresolved", "thread_history_unavailable")

    try:
        async for message in history(limit=None, oldest_first=True):
            message_id = getattr(message, "id", None)
            author = getattr(message, "author", None)
            channel = getattr(message, "channel", None)
            if not _positive_snowflake(message_id):
                continue
            if getattr(channel, "id", None) != expected_thread_id:
                continue
            if message_id <= after_message_id:
                continue
            if getattr(author, "id", None) == client_id and getattr(author, "bot", False) is False:
                return IntakeMessageLookup(message, "found", "exact_client_message")
    except Exception as error:
        raise DiscordIntakeRecoveryUnresolved("thread_history_scan_failed") from error

    return IntakeMessageLookup(None, "absent", "history_scanned_no_client_message")


async def find_first_client_task(
    thread,
    *,
    expected_thread_id: int,
    expected_parent_channel_id: int,
    client_id: int,
    source_message_id: int,
) -> IntakeMessageLookup:
    """Find first client-authored message after the persisted order starter."""
    return await find_next_client_message(
        thread,
        expected_thread_id=expected_thread_id,
        expected_parent_channel_id=expected_parent_channel_id,
        client_id=client_id,
        after_message_id=source_message_id,
    )
