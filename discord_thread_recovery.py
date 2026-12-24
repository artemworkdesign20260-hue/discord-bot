"""Read-only reconciliation of an existing Discord thread from its starter message.

This module deliberately never creates a thread. A caller must separately hold
an active order lease before persisting a recovered thread or resuming work.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import discord


ThreadLookupStatus = Literal["found", "absent", "unresolved"]


@dataclass(frozen=True)
class ExistingThreadLookup:
    """Result of an exact, read-only Discord thread lookup."""

    status: ThreadLookupStatus
    thread: discord.Thread | None = None
    reason: str = ""


def _positive_snowflake(value: object) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and value > 0
    )


async def fetch_existing_order_thread(
    bot,
    *,
    source_channel_id: int,
    source_message_id: int,
) -> ExistingThreadLookup:
    """Find only the thread attached to the exact persisted starter message.

    A NotFound from Message.fetch_thread() is the sole result classified as
    absent. Missing source messages, inaccessible channels, permission errors,
    timeouts, malformed identities, and unexpected response types are
    unresolved and must not trigger a replacement create_thread() call.
    """
    if not _positive_snowflake(source_channel_id):
        return ExistingThreadLookup("unresolved", reason="invalid_source_channel_id")
    if not _positive_snowflake(source_message_id):
        return ExistingThreadLookup("unresolved", reason="invalid_source_message_id")

    channel = bot.get_channel(source_channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(source_channel_id)
        except Exception:
            return ExistingThreadLookup("unresolved", reason="source_channel_unavailable")

    if getattr(channel, "id", None) != source_channel_id:
        return ExistingThreadLookup("unresolved", reason="source_channel_identity_mismatch")

    fetch_message = getattr(channel, "fetch_message", None)
    if not callable(fetch_message):
        return ExistingThreadLookup("unresolved", reason="source_channel_not_messageable")

    try:
        message = await fetch_message(source_message_id)
    except Exception:
        return ExistingThreadLookup("unresolved", reason="source_message_unavailable")

    message_channel = getattr(message, "channel", None)
    if (
        getattr(message, "id", None) != source_message_id
        or getattr(message_channel, "id", None) != source_channel_id
    ):
        return ExistingThreadLookup("unresolved", reason="source_message_identity_mismatch")

    fetch_thread = getattr(message, "fetch_thread", None)
    if not callable(fetch_thread):
        return ExistingThreadLookup("unresolved", reason="source_message_has_no_thread_fetch")

    try:
        thread = await fetch_thread()
    except discord.NotFound:
        return ExistingThreadLookup("absent", reason="thread_not_found")
    except Exception:
        return ExistingThreadLookup("unresolved", reason="thread_lookup_failed")

    if not isinstance(thread, discord.Thread):
        return ExistingThreadLookup("unresolved", reason="response_not_thread")
    if thread.id != source_message_id:
        return ExistingThreadLookup("unresolved", reason="thread_starter_mismatch")
    if thread.parent_id != source_channel_id:
        return ExistingThreadLookup("unresolved", reason="thread_parent_mismatch")

    return ExistingThreadLookup("found", thread=thread, reason="exact_identity_match")
