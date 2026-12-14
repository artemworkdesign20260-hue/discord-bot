"""Independent Discord bot identity comparison helpers."""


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
