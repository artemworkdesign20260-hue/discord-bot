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


def normalize_groq_tpm_settings(
    limit: int,
    reserve: int,
    minimum_completion: int,
) -> tuple[int, int, int]:
    """Keep the rolling TPM reserve and minimum output budget internally consistent."""
    if any(
        isinstance(value, bool) or not isinstance(value, int)
        for value in (limit, reserve, minimum_completion)
    ):
        raise TypeError("Groq TPM settings must be integers.")
    if not 1024 <= limit <= 1_000_000:
        raise ValueError("Groq TPM limit must be between 1024 and 1000000.")

    # Preserve at least 512 tokens for a minimal prompt plus completion.
    normalized_reserve = min(max(0, reserve), limit - 512)
    # The local prompt estimator has a 200-token minimum. Ensure the configured
    # minimum completion can fit even when the prompt is at that minimum.
    maximum_minimum_completion = limit - normalized_reserve - 200
    normalized_minimum_completion = min(
        max(64, minimum_completion),
        maximum_minimum_completion,
    )
    return limit, normalized_reserve, normalized_minimum_completion
