"""Helpers for interpreting Groq rate-limit reset hints."""
import re


def parse_retry_delay_seconds(value: str | None) -> int | None:
    """Parse numeric seconds or compound values such as 1m30s."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().lower()

    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return max(1, int(float(text) + 0.999))

    parts = re.findall(r"(\d+(?:\.\d+)?)(ms|s|m|h)", text)
    if not parts or "".join(number + unit for number, unit in parts) != text:
        return None

    multipliers = {"ms": 0.001, "s": 1, "m": 60, "h": 3600}
    total = sum(float(number) * multipliers[unit] for number, unit in parts)
    return max(1, int(total + 0.999))


def is_groq_tpm_limit_error(status: int, message: str) -> bool:
    """Recognize only provider errors that explicitly identify a TPM limit."""
    if status not in {413, 429} or not isinstance(message, str):
        return False
    normalized = message.casefold()
    return "tokens per minute" in normalized or re.search(r"\btpm\b", normalized) is not None


def is_retryable_groq_status(status: int) -> bool:
    """Return whether a Groq HTTP response is safe to retry with backoff."""
    if isinstance(status, bool) or not isinstance(status, int):
        return False
    return status in {408, 413, 425, 429, 500, 502, 503, 504}
