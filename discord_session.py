"""Safe cleanup for discord.py HTTP sessions after failed startup attempts."""


async def close_http_session(client) -> bool:
    """Close the current HTTP session without closing the reusable Discord client."""
    http = getattr(client, "http", None)
    close = getattr(http, "close", None)
    if not callable(close):
        return False
    try:
        await close()
    except Exception:
        return False
    return True
