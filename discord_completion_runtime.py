"""Durable, read-only-reconcilable Discord completion notices."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from typing import Any

from provider_operation_runtime import execute_fenced_provider_operation


async def send_discord_message_once(
    http_client,
    route_factory,
    channel,
    content: str,
    nonce: str,
) -> dict[str, str]:
    """Send via discord.py's rate-limit-aware HTTP client with enforce_nonce."""
    channel_id = getattr(channel, "id", None)
    if isinstance(channel_id, bool) or not isinstance(channel_id, int) or channel_id <= 0:
        raise ValueError("Discord channel must have a positive integer ID")
    route = route_factory(
        "POST",
        "/channels/{channel_id}/messages",
        channel_id=channel_id,
    )
    response = await http_client.request(
        route,
        json={
            "content": content,
            "nonce": nonce,
            "enforce_nonce": True,
            "allowed_mentions": {"parse": []},
        },
    )
    if not isinstance(response, dict):
        raise ValueError("Discord create-message response was not an object")
    message_id = response.get("id")
    returned_channel_id = response.get("channel_id")
    if not isinstance(message_id, (str, int)) or not str(message_id).isdigit():
        raise ValueError("Discord create-message response had no valid message ID")
    if returned_channel_id is not None and str(returned_channel_id) != str(channel_id):
        raise ValueError("Discord create-message response returned a different channel")
    return {
        "message_id": str(message_id),
        "channel_id": str(channel_id),
    }


def completion_notice_nonce(*, order_id: int, channel_id: int) -> str:
    """Return a stable Discord nonce (25 characters maximum) for this notice."""
    material = f"grox:completion:{order_id}:{channel_id}".encode("ascii")
    return hashlib.sha256(material).hexdigest()[:25]


async def send_order_completion_notice(
    writer,
    *,
    order_id: int,
    channel,
    bot_user_id: int,
    content: str,
    send_once: Callable[[str, str], Awaitable[dict[str, Any]]],
    definitive_no_effect: Callable[[Exception], bool],
    history_limit: int | None = 100,
    reconcile_planned: bool = False,
) -> dict[str, Any]:
    """Send once under the operation ledger; recover only by exact history match.

    The nonce is stable and sent to Discord for correlation. It is not treated
    as a durable deduplication guarantee for bot messages. A later worker
    searches the exact thread for the exact bot-authored content. A negative
    history lookup never authorizes another send because the previous sender
    may still be late.
    """
    if isinstance(order_id, bool) or not isinstance(order_id, int) or order_id <= 0:
        raise ValueError("order_id must be a positive integer")
    if isinstance(bot_user_id, bool) or not isinstance(bot_user_id, int) or bot_user_id <= 0:
        raise ValueError("bot_user_id must be a positive integer")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("completion notice content must be non-empty")

    channel_id = getattr(channel, "id", None)
    if isinstance(channel_id, bool) or not isinstance(channel_id, int) or channel_id <= 0:
        raise ValueError("completion notice channel must have a positive integer ID")

    content_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
    nonce = completion_notice_nonce(order_id=order_id, channel_id=channel_id)
    identity = {
        "order_id": order_id,
        "channel_id": str(channel_id),
        "bot_user_id": str(bot_user_id),
        "message_kind": "order_completed",
        "content_sha256": content_sha256,
        "nonce": nonce,
    }
    fingerprint_payload = {
        "identity": identity,
        "content_sha256": content_sha256,
    }
    request_fingerprint = "sha256:" + hashlib.sha256(
        json.dumps(
            fingerprint_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()

    async def submit():
        evidence = await send_once(content, nonce)
        if not isinstance(evidence, dict) or not evidence:
            raise ValueError("Discord send returned no message evidence")
        message_id = evidence.get("message_id")
        returned_channel_id = evidence.get("channel_id")
        if not isinstance(message_id, str) or not message_id.isdigit():
            raise ValueError("Discord send returned no valid message ID")
        if str(returned_channel_id) != str(channel_id):
            raise ValueError("Discord send returned a different channel ID")
        return {
            "message_id": message_id,
            "channel_id": str(channel_id),
            "nonce": nonce,
            "content_sha256": content_sha256,
            "reconciled": False,
        }

    if history_limit is not None and (
        isinstance(history_limit, bool)
        or not isinstance(history_limit, int)
        or history_limit <= 0
    ):
        raise ValueError("history_limit must be None or a positive integer")

    async def reconcile():
        async for message in channel.history(limit=history_limit):
            author = getattr(message, "author", None)
            if (
                getattr(author, "id", None) == bot_user_id
                and getattr(message, "content", None) == content
            ):
                message_id = getattr(message, "id", None)
                if isinstance(message_id, int) and message_id > 0:
                    return {
                        "message_id": str(message_id),
                        "channel_id": str(channel_id),
                        "nonce": nonce,
                        "content_sha256": content_sha256,
                        "reconciled": True,
                    }
        return None

    return await execute_fenced_provider_operation(
        writer,
        order_id=order_id,
        operation_key=f"discord_completion_notice:{channel_id}",
        provider="discord",
        operation_kind="send_completion_notice",
        provider_identity=identity,
        fingerprint_version="sha256-json-v1",
        request_fingerprint=request_fingerprint,
        submit=submit,
        reconcile=reconcile,
        definitive_no_effect=definitive_no_effect,
        reconcile_planned=reconcile_planned,
    )
