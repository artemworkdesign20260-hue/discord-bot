"""Helpers for interpreting Groq rate-limit reset hints."""
import math
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, localcontext
from email.utils import parsedate_to_datetime


_MAX_RETRY_DELAY_SECONDS = 2_147_483_647
MAX_SUPPORTED_GROQ_RETRY_DELAY_SECONDS = 86_400



def build_groq_messages(prompt: str, system_prompt: str | None = None) -> list[dict]:
    """Build role-separated chat messages while keeping legacy user-only calls."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("Порожній запит до Groq.")
    if system_prompt is not None and (
        not isinstance(system_prompt, str) or not system_prompt.strip()
    ):
        raise ValueError("Системна інструкція Groq має бути непорожнім текстом.")
    if system_prompt is None:
        return [{"role": "user", "content": prompt}]
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": prompt},
    ]


def _ceil_retry_delay(seconds: Decimal) -> int:
    """Round up an exact parsed delay while keeping hostile values bounded."""
    if not seconds.is_finite() or seconds >= Decimal(_MAX_RETRY_DELAY_SECONDS):
        return _MAX_RETRY_DELAY_SECONDS
    return max(1, int(seconds.to_integral_value(rounding=ROUND_CEILING)))


def parse_retry_delay_seconds(value: str | None) -> int | None:
    """Parse numeric seconds or compound values such as 1m30s."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().lower()
    # Avoid spending unbounded CPU/memory parsing attacker-controlled headers.
    if len(text) > 20_000:
        return _MAX_RETRY_DELAY_SECONDS

    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        try:
            return _ceil_retry_delay(Decimal(text))
        except (InvalidOperation, ValueError):
            return _MAX_RETRY_DELAY_SECONDS

    parts = re.findall(r"(\d+(?:\.\d+)?)(ms|s|m|h)", text)
    if not parts or "".join(number + unit for number, unit in parts) != text:
        return None
    multipliers = {
        "ms": Decimal("0.001"), "s": Decimal(1),
        "m": Decimal(60), "h": Decimal(3600),
    }
    try:
        with localcontext() as context:
            context.prec = max(50, len(text) + 10)
            total = sum(
                (Decimal(number) * multipliers[unit] for number, unit in parts),
                Decimal(0),
            )
        return _ceil_retry_delay(total)
    except (InvalidOperation, ValueError):
        return _MAX_RETRY_DELAY_SECONDS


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



def compute_groq_retry_delay(
    base_delay: int | float,
    *,
    retry_delay_hint: int | float | None = None,
    error_message: str = "",
    jitter: float = 0.0,
) -> int | float:
    """Never shorten a provider-supplied retry delay."""
    def valid_delay(value):
        return (
            not isinstance(value, bool)
            and isinstance(value, (int, float))
            and value >= 0
            and (not isinstance(value, float) or math.isfinite(value))
        )

    for name, value in (("base_delay", base_delay), ("jitter", jitter)):
        if not valid_delay(value):
            raise ValueError(f"{name} must be a finite non-negative number")
    if retry_delay_hint is not None and not valid_delay(retry_delay_hint):
        raise ValueError("retry_delay_hint must be a finite non-negative number or None")
    if not isinstance(error_message, str):
        raise TypeError("error_message must be a string")

    delay = max(base_delay, retry_delay_hint or 0)
    match = re.search(
        r"(?:try again in|retry after)\s*((?:[0-9]+(?:\.[0-9]+)?(?:ms|s|m|h))+|[0-9]+(?:\.[0-9]+)?)",
        error_message,
        re.IGNORECASE,
    )
    if match:
        provider_delay = parse_retry_delay_seconds(match.group(1))
        if provider_delay is not None:
            delay = max(delay, provider_delay + jitter)
    if delay > MAX_SUPPORTED_GROQ_RETRY_DELAY_SECONDS:
        raise ValueError(
            "Groq Retry-After exceeds the supported 24-hour wait; refusing an early retry."
        )
    return delay



def parse_retry_after_header(value, *, now: datetime | None = None) -> int | None:
    """Parse Retry-After delay-seconds, compound seconds, or an HTTP date."""
    seconds = parse_retry_delay_seconds(value)
    if seconds is not None:
        return seconds
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        reference = now or datetime.now(timezone.utc)
        if reference.tzinfo is None:
            reference = reference.replace(tzinfo=timezone.utc)
        remaining = (retry_at - reference).total_seconds()
        if not math.isfinite(remaining):
            return None
        return max(0, math.ceil(remaining))
    except (TypeError, ValueError, OverflowError):
        return None


def groq_retry_delay_hint(status: int, headers, error_message: str) -> int | None:
    """Extract Retry-After for standard throttling and token-reset hints for TPM."""
    if not isinstance(status, int) or isinstance(status, bool):
        return None
    if not isinstance(error_message, str):
        error_message = ""

    def header(*names):
        if headers is None:
            return None
        getter = getattr(headers, "get", None)
        if callable(getter):
            for name in names:
                value = getter(name)
                if value:
                    return value
        try:
            lowered = {str(key).lower(): value for key, value in headers.items()}
        except (AttributeError, TypeError, ValueError):
            return None
        for name in names:
            value = lowered.get(name.lower())
            if value:
                return value
        return None

    retry_after = parse_retry_after_header(header("retry-after", "Retry-After"))
    if status in {429, 503} and retry_after is not None:
        return retry_after
    if is_groq_tpm_limit_error(status, error_message):
        token_reset = parse_retry_delay_seconds(
            header("x-ratelimit-reset-tokens", "X-RateLimit-Reset-Tokens")
        )
        return retry_after or token_reset or 60
    return None
