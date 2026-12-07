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

    # discord.py 2.7.x closes the session's connector but keeps the connector
    # reference. Reset it to None so the next static_login() lets aiohttp create
    # a fresh default connector instead of reusing the closed one.
    if hasattr(http, "connector"):
        http.connector = None

    return True
