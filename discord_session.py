"""Safe cleanup for discord.py HTTP sessions after failed startup attempts."""

from discord.utils import MISSING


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
    # reference. Its next static_login() reuses that closed connector unless
    # it is reset to MISSING, causing every retry to fail with RuntimeError.
    if hasattr(http, "connector"):
        http.connector = MISSING

    return True
