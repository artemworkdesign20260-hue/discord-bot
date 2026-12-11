"""Safe parsing for integer environment settings."""


def parse_int_setting(
    value,
    default: int,
    *,
    minimum: int,
    maximum: int,
) -> int:
    """Parse an integer setting and fall back safely for malformed/out-of-range input."""
    if (
        isinstance(default, bool)
        or not isinstance(default, int)
        or isinstance(minimum, bool)
        or not isinstance(minimum, int)
        or isinstance(maximum, bool)
        or not isinstance(maximum, int)
        or minimum > maximum
        or not minimum <= default <= maximum
    ):
        raise ValueError("Invalid integer-setting bounds or default.")

    if isinstance(value, bool):
        return default
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return default
    elif not isinstance(value, int):
        return default

    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return default

    if not minimum <= parsed <= maximum:
        return default
    return parsed
