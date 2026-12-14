"""Helpers for interpreting provider retry hints."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math
import re


_MAX_RETRY_DELAY_SECONDS = 2_147_483_647


def _ceil_retry_delay(seconds: float) -> int:
    """Round up a parsed delay while keeping hostile values finite and bounded."""
    if not math.isfinite(seconds) or seconds >= _MAX_RETRY_DELAY_SECONDS:
        return _MAX_RETRY_DELAY_SECONDS
    return max(1, math.ceil(seconds))


def parse_retry_delay_seconds(value: str | None) -> int | None:
    """Parse Retry-After seconds, HTTP dates, or provider durations like 1m30s."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().lower()

    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        try:
            return _ceil_retry_delay(float(text))
        except (OverflowError, ValueError):
            return _MAX_RETRY_DELAY_SECONDS

    parts = re.findall(r"(\d+(?:\.\d+)?)(ms|s|m|h)", text)
    if parts and "".join(number + unit for number, unit in parts) == text:
        multipliers = {"ms": 0.001, "s": 1, "m": 60, "h": 3600}
        try:
            total = sum(float(number) * multipliers[unit] for number, unit in parts)
        except (OverflowError, ValueError):
            return _MAX_RETRY_DELAY_SECONDS
        return _ceil_retry_delay(total)

    # RFC 9110 also permits an HTTP-date in Retry-After. Provider-specific
    # reset headers may still use the numeric/compound formats above.
    try:
        retry_at = parsedate_to_datetime(value.strip())
        if retry_at is None:
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        delay = (retry_at - datetime.now(timezone.utc)).total_seconds()
        return _ceil_retry_delay(max(0.0, delay))
    except (OverflowError, TypeError, ValueError):
        return None


def provider_retry_delay_hint(headers, provider: str, status: int, *, is_tpm_limit: bool = False) -> int | None:
    """Read provider Retry-After hints for every retryable response."""
    headers = headers or {}
    retry_after = headers.get("Retry-After") or headers.get("retry-after")
    delay = parse_retry_delay_seconds(retry_after)
    if provider == "groq" and (status == 429 or is_tpm_limit):
        delay = delay or parse_retry_delay_seconds(
            headers.get("x-ratelimit-reset-tokens")
        )
    if status == 429 and delay is None:
        return 60
    return delay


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


def select_retry_delay_seconds(
    backoff_seconds: float,
    provider_delay_seconds: float | None,
    *,
    max_provider_delay_seconds: float = 3600,
) -> float:
    """Respect provider retry hints; fail closed instead of retrying too early."""
    backoff = float(backoff_seconds)
    if not math.isfinite(backoff) or backoff < 0:
        raise ValueError("backoff_seconds must be finite and non-negative.")
    if provider_delay_seconds is None:
        return min(120.0, backoff)

    provider_delay = float(provider_delay_seconds)
    maximum = float(max_provider_delay_seconds)
    if (
        not math.isfinite(provider_delay)
        or not math.isfinite(maximum)
        or provider_delay < 0
        or maximum < 0
    ):
        raise ValueError("Retry delay values must be finite and non-negative.")
    if provider_delay > maximum:
        raise ValueError(
            "Provider retry delay exceeds the safe maximum; refusing an early retry."
        )
    return max(backoff, provider_delay)
