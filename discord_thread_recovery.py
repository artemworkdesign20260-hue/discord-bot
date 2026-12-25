"""Lease-fenced Discord order-thread creation and exact recovery.

The operation ledger is the durable submission barrier. Once submission is
authorized, a successor may only reconcile the exact starter message; a
negative lookup never authorizes a second create.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Awaitable, Callable, Literal

import discord

from provider_operation_runtime import execute_fenced_provider_operation


ThreadLookupStatus = Literal["found", "absent", "unresolved"]


@dataclass(frozen=True)
class ExistingThreadLookup:
    status: ThreadLookupStatus
    thread: discord.Thread | None = None
    reason: str = ""


class DiscordThreadRecoveryUnresolved(RuntimeError):
    """The exact Discord thread identity could not be established safely."""


class DiscordThreadRateLimitRetryUnrepresentable(RuntimeError):
    """A Discord 429 had no effect, but its Retry-After cannot be represented safely."""


async def fetch_existing_order_thread(
    bot,
    *,
    source_channel_id: int,
    source_message_id: int,
) -> ExistingThreadLookup:
    """Find only the thread attached to the exact persisted starter message."""
    if (
        isinstance(source_channel_id, bool)
        or not isinstance(source_channel_id, int)
        or source_channel_id <= 0
    ):
        return ExistingThreadLookup("unresolved", reason="invalid_source_channel_id")
    if (
        isinstance(source_message_id, bool)
        or not isinstance(source_message_id, int)
        or source_message_id <= 0
    ):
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


async def create_or_recover_order_thread(
    bot,
    message: discord.Message,
    order,
    *,
    order_writer,
    create_thread: Callable[[], Awaitable[discord.Thread]],
) -> discord.Thread:
    """Create one thread under a durable submission fence, or recover its exact identity.

    PLANNED may be preflighted and submitted once. SUBMISSION_POSSIBLE and
    OUTCOME_UNKNOWN are reconciliation-only. The caller's create_thread
    callback may retry only provider responses that definitively have no
    effect (for example Discord 429); transport ambiguity must propagate.
    """
    source_channel_id = getattr(getattr(message, "channel", None), "id", None)
    source_message_id = getattr(message, "id", None)
    order_id = getattr(order, "order_id", None)
    if any(
        isinstance(value, bool) or not isinstance(value, int) or value <= 0
        for value in (source_channel_id, source_message_id, order_id)
    ):
        raise ValueError("order thread creation requires positive persisted Discord and order IDs")

    thread_name = f"Grox Order #{order_id}"
    provider_identity = {
        "source_channel_id": source_channel_id,
        "source_message_id": source_message_id,
        "thread_name": thread_name,
        "auto_archive_duration": 1440,
    }
    canonical = json.dumps(
        provider_identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    fingerprint = "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    operation_key = f"discord_order_thread:{source_message_id}"
    resolved_thread: discord.Thread | None = None

    async def reconcile():
        nonlocal resolved_thread
        lookup = await fetch_existing_order_thread(
            bot,
            source_channel_id=source_channel_id,
            source_message_id=source_message_id,
        )
        if lookup.status == "unresolved":
            raise DiscordThreadRecoveryUnresolved(lookup.reason)
        if lookup.status == "absent":
            return None
        resolved_thread = lookup.thread
        return {
            "thread_id": lookup.thread.id,
            "source_channel_id": source_channel_id,
            "source_message_id": source_message_id,
        }

    async def submit():
        nonlocal resolved_thread
        thread = await create_thread()
        if not isinstance(thread, discord.Thread):
            raise TypeError("Discord thread create returned an unexpected response type")
        if thread.id != source_message_id or thread.parent_id != source_channel_id:
            raise ValueError("Discord thread create returned a mismatched identity")
        resolved_thread = thread
        return {
            "thread_id": thread.id,
            "source_channel_id": source_channel_id,
            "source_message_id": source_message_id,
        }

    evidence = await execute_fenced_provider_operation(
        order_writer,
        order_id=order_id,
        operation_key=operation_key,
        provider="discord",
        operation_kind="create_order_thread",
        provider_identity=provider_identity,
        fingerprint_version="sha256-json-v1",
        request_fingerprint=fingerprint,
        submit=submit,
        reconcile=reconcile,
        definitive_no_effect=lambda error: isinstance(
            error, DiscordThreadRateLimitRetryUnrepresentable
        ),
        reconcile_planned=True,
    )

    if (
        evidence.get("thread_id") != source_message_id
        or evidence.get("source_channel_id") != source_channel_id
        or evidence.get("source_message_id") != source_message_id
    ):
        raise DiscordThreadRecoveryUnresolved("stored_thread_evidence_identity_mismatch")

    if resolved_thread is not None:
        return resolved_thread

    # A previously confirmed operation may be resumed by another process.
    # Re-fetch the exact starter's thread; stored IDs alone are not sufficient.
    lookup = await fetch_existing_order_thread(
        bot,
        source_channel_id=source_channel_id,
        source_message_id=source_message_id,
    )
    if lookup.status != "found":
        raise DiscordThreadRecoveryUnresolved(
            f"confirmed_thread_not_currently_verifiable:{lookup.reason}"
        )
    return lookup.thread
