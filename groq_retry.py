"""Helpers for interpreting Groq rate-limit reset hints."""
import math
import re


_MAX_RETRY_DELAY_SECONDS = 2_147_483_647


def _ceil_retry_delay(seconds: float) -> int:
    """Round up a parsed delay while keeping hostile values finite and bounded."""
    if not math.isfinite(seconds) or seconds >= _MAX_RETRY_DELAY_SECONDS:
        return _MAX_RETRY_DELAY_SECONDS
    return max(1, math.ceil(seconds))


def parse_retry_delay_seconds(value: str | None) -> int | None:
    """Parse numeric seconds or compound values such as 1m30s."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().lower()

    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        try:
            return _ceil_retry_delay(float(text))
        except (OverflowError, ValueError):
            return _MAX_RETRY_DELAY_SECONDS

    parts = re.findall(r"(\d+(?:\.\d+)?)(ms|s|m|h)", text)
    if not parts or "".join(number + unit for number, unit in parts) != text:
        return None

    multipliers = {"ms": 0.001, "s": 1, "m": 60, "h": 3600}
    try:
        total = sum(float(number) * multipliers[unit] for number, unit in parts)
    except (OverflowError, ValueError):
        return _MAX_RETRY_DELAY_SECONDS
    return _ceil_retry_delay(total)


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


def is_retryable_groq_error(status: int, message: str) -> bool:
    """Retry 413 only when Groq explicitly identifies a TPM quota rejection."""
    if status == 413:
        return is_groq_tpm_limit_error(status, message)
    return is_retryable_groq_status(status)


def format_groq_response(content, finish_reason, usage, return_metadata):
    """Validate provider completion state and preserve exact continuation boundaries."""
    if finish_reason not in ("stop", "length"):
        raise RuntimeError(
            "Groq завершив генерацію з неприйнятною або невідомою причиною "
            f"({finish_reason!r}); відповідь відхилено."
        )
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError(
            "Groq повернув порожній або некоректний вміст; відповідь відхилено."
        )
    if return_metadata:
        return {
            "content": content,
            "finish_reason": finish_reason,
            "usage": usage if isinstance(usage, dict) else {},
        }
    if finish_reason == "length":
        raise RuntimeError("Groq обрізав відповідь за лімітом токенів; результат відхилено.")
    return content.strip()
