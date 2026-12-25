"""Read-only Discord intake history recovery."""
from __future__ import annotations

import asyncio
import math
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

async def wait_for_next_client_message(
    bot,
    thread,
    *,
    expected_thread_id: int,
    expected_parent_channel_id: int,
    client_id: int,
    after_message_id: int,
    timeout: float,
) -> IntakeMessageLookup:
    """Avoid the history-scan/event-listener race while waiting for client input.

    Register the live Discord listener first, then scan persisted history. If
    history is empty, the already-registered listener remains active. A timeout
    is distinct from a successful empty history scan.
    """
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        return IntakeMessageLookup(None, "unresolved", "invalid_timeout")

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

    def check(message):
        author = getattr(message, "author", None)
        channel = getattr(message, "channel", None)
        message_id = getattr(message, "id", None)
        return (
            _positive_snowflake(message_id)
            and message_id > after_message_id
            and getattr(channel, "id", None) == expected_thread_id
            and getattr(author, "id", None) == client_id
            and getattr(author, "bot", False) is False
        )

    wait_for = getattr(bot, "wait_for", None)
    if not callable(wait_for):
        return IntakeMessageLookup(None, "unresolved", "discord_wait_for_unavailable")

    waiter = asyncio.create_task(
        wait_for("message", check=check, timeout=timeout)
    )
    try:
        # Ensure discord.py has registered the listener before history begins.
        await asyncio.sleep(0)
        history_result = await find_next_client_message(
            thread,
            expected_thread_id=expected_thread_id,
            expected_parent_channel_id=expected_parent_channel_id,
            client_id=client_id,
            after_message_id=after_message_id,
        )
        if history_result.status == "unresolved":
            raise DiscordIntakeRecoveryUnresolved(history_result.reason)
        if history_result.status == "found":
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
            return history_result

        try:
            live_message = await waiter
        except asyncio.TimeoutError:
            return IntakeMessageLookup(None, "timeout", "client_message_wait_timeout")
        except Exception as error:
            raise DiscordIntakeRecoveryUnresolved(
                "live_client_message_wait_failed"
            ) from error
        if not check(live_message):
            return IntakeMessageLookup(None, "unresolved", "live_message_identity_mismatch")
        return IntakeMessageLookup(live_message, "found", "live_client_message")
    except asyncio.CancelledError:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        raise
    except Exception:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        raise

async def find_bot_message_after_cursor(
    thread,
    *,
    expected_thread_id: int,
    bot_id: int,
    after_message_id: int,
    content: str,
) -> IntakeMessageLookup:
    """Find an exact bot-authored message strictly after the durable intake cursor."""
    for name, value in (
        ("expected_thread_id", expected_thread_id),
        ("bot_id", bot_id),
        ("after_message_id", after_message_id),
    ):
        if not _positive_snowflake(value):
            return IntakeMessageLookup(None, "unresolved", f"invalid_{name}")
    if not isinstance(content, str) or not content:
        return IntakeMessageLookup(None, "unresolved", "invalid_content")
    if getattr(thread, "id", None) != expected_thread_id:
        return IntakeMessageLookup(None, "unresolved", "thread_identity_mismatch")
    history = getattr(thread, "history", None)
    if not callable(history):
        return IntakeMessageLookup(None, "unresolved", "thread_history_unavailable")
    try:
        async for message in history(limit=None, oldest_first=True):
            message_id = getattr(message, "id", None)
            author = getattr(message, "author", None)
            channel = getattr(message, "channel", None)
            if not _positive_snowflake(message_id) or message_id <= after_message_id:
                continue
            if getattr(channel, "id", None) != expected_thread_id:
                continue
            if getattr(author, "id", None) != bot_id:
                continue
            if getattr(message, "content", None) == content:
                return IntakeMessageLookup(message, "found", "exact_bot_message_after_cursor")
    except Exception as error:
        raise DiscordIntakeRecoveryUnresolved("thread_history_scan_failed") from error
    return IntakeMessageLookup(None, "absent", "history_scanned_no_exact_bot_message")

