"""Independent Discord bot identity verification helpers."""

import asyncio
import json

import aiohttp

from render_deploy import normalize_discord_token


async def fetch_generated_discord_bot_identity(token: str) -> int:
    """Ask Discord which bot owns the supplied token; never log or return the token."""
    normalized = normalize_discord_token(token)
    if not normalized:
        raise RuntimeError("Generated Discord bot token is missing.")

    timeout = aiohttp.ClientTimeout(total=15)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                "https://discord.com/api/v10/users/@me",
                headers={"Authorization": "Bot " + normalized},
            ) as response:
                if response.status != 200:
                    raise RuntimeError(
                        f"Discord rejected the generated bot token (HTTP {response.status})."
                    )
                payload = await response.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError, json.JSONDecodeError) as error:
        raise RuntimeError(
            "Could not independently verify the generated Discord bot identity."
        ) from error

    if (
        not isinstance(payload, dict)
        or payload.get("bot") is not True
        or not isinstance(payload.get("id"), str)
        or not payload["id"].isascii()
        or not payload["id"].isdigit()
    ):
        raise RuntimeError("Discord did not return a valid bot identity.")
    return int(payload["id"])


def discord_bot_identity_matches(expected_bot_id, reported_bot_id) -> bool:
    """Require a positive integer ID matching the identity returned by Discord API."""
    return (
        isinstance(expected_bot_id, int)
        and not isinstance(expected_bot_id, bool)
        and expected_bot_id > 0
        and isinstance(reported_bot_id, int)
        and not isinstance(reported_bot_id, bool)
        and reported_bot_id == expected_bot_id
    )
