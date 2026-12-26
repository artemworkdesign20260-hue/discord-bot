"""Gemini Developer API adapter for Grox code-generation tasks."""
import asyncio
import math
import random
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from email.utils import parsedate_to_datetime

from google.genai import types


_TRANSIENT_MARKERS = (
    "rate limit", "resource exhausted", "unavailable", "temporarily",
    "deadline", "timeout", "overloaded", "service unavailable", "high demand",
)
_TRANSIENT_STATUS_PATTERN = re.compile(r"(?<!\d)(?:408|425|429|500|502|503|504)(?!\d)")



_MAX_RETRY_AFTER_SECONDS = 86_400


def _retry_after_seconds(error: Exception, *, now: datetime | None = None) -> int | None:
    """Read Google GenAI's original HTTP retry hints without shortening them."""
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", None)
    getter = getattr(headers, "get", None)
    if not callable(getter):
        return None

    def _bounded_decimal_seconds(value, *, milliseconds=False):
        text = str(value).strip()
        # Bound untrusted provider headers before Decimal parses large coefficients.
        if len(text) > 20_000:
            raise ValueError(
                "Gemini Retry-After exceeds the supported 24-hour wait; refusing an early retry."
            )
        try:
            number = Decimal(text)
        except (InvalidOperation, TypeError, ValueError):
            return None
        if not number.is_finite() or number < 0:
            return None
        # Compare before integer conversion. For millisecond headers, avoid
        # Decimal division: context rounding could erase a tiny excess over
        # the 24-hour boundary and permit an early retry.
        limit = Decimal(_MAX_RETRY_AFTER_SECONDS)
        if milliseconds:
            if number > limit * Decimal(1000):
                raise ValueError(
                    "Gemini Retry-After exceeds the supported 24-hour wait; refusing an early retry."
                )
            rounded_milliseconds = int(
                number.to_integral_value(rounding=ROUND_CEILING)
            )
            return (rounded_milliseconds + 999) // 1000
        if number > limit:
            raise ValueError(
                "Gemini Retry-After exceeds the supported 24-hour wait; refusing an early retry."
            )
        return int(number.to_integral_value(rounding=ROUND_CEILING))

    retry_after_ms = getter("retry-after-ms")
    if retry_after_ms is not None:
        milliseconds = _bounded_decimal_seconds(retry_after_ms, milliseconds=True)
        if milliseconds is not None:
            return milliseconds

    value = getter("retry-after")
    if not isinstance(value, str) or not value.strip():
        return None
    seconds = _bounded_decimal_seconds(value)
    if seconds is not None:
        return seconds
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
        seconds = max(0, math.ceil(remaining))
    except (TypeError, ValueError, OverflowError):
        return None

    if seconds > _MAX_RETRY_AFTER_SECONDS:
        raise ValueError(
            "Gemini Retry-After exceeds the supported 24-hour wait; refusing an early retry."
        )
    return seconds

def create_gemini_client(api_key: str | None, *, client_factory):
    """Create a Gemini client with SDK retries disabled.

    Grox owns retry timing and request-budget reservations. Leaving the SDK's
    default retries enabled would allow one budget debit to trigger multiple
    hidden HTTP requests.
    """
    if not isinstance(api_key, str) or not api_key.strip():
        return None
    return client_factory(
        api_key=api_key,
        http_options=types.HttpOptions(
            retry_options=types.HttpRetryOptions(attempts=1)
        ),
    )


def _is_transient_error(error: Exception) -> bool:
    # Google GenAI APIError exposes the authoritative HTTP status as .code.
    # Do not let incidental words in a permanent 4xx message trigger retries.
    status = getattr(error, "code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status in {408, 425, 429, 500, 502, 503, 504}

    message = str(error).lower()
    if (
        _TRANSIENT_STATUS_PATTERN.search(message)
        or any(marker in message for marker in _TRANSIENT_MARKERS)
        or isinstance(error, (asyncio.TimeoutError, OSError))
    ):
        return True

    module = type(error).__module__
    mro_names = {base.__name__ for base in type(error).__mro__}
    return module.startswith(("httpx", "httpcore")) and bool(
        mro_names
        & {
            "ConnectError", "ConnectTimeout", "ReadTimeout", "WriteTimeout",
            "PoolTimeout", "TimeoutException", "NetworkError",
            "RemoteProtocolError",
        }
    )


def _response_metadata(response):
    candidates = getattr(response, "candidates", None) or []
    finish_reason = None
    if candidates:
        reason = getattr(candidates[0], "finish_reason", None)
        finish_reason = getattr(reason, "name", None) or (
            str(reason) if reason is not None else None
        )
    usage_metadata = getattr(response, "usage_metadata", None)
    usage = {}
    if usage_metadata is not None:
        for key in ("prompt_token_count", "candidates_token_count", "total_token_count"):
            value = getattr(usage_metadata, key, None)
            if value is not None:
                usage[key] = value
    truncated = str(finish_reason).upper() in {
        "MAX_TOKENS", "FINISHREASON.MAX_TOKENS"
    }
    return ("length" if truncated else finish_reason), usage


async def generate_gemini_text(
    client, model: str, prompt: str, max_output_tokens: int, *,
    retries: int = 3, timeout_seconds: int = 180, return_metadata: bool = False,
    request_budget: dict | None = None, on_request=None,
):
    """Generate text with bounded retries; never accept an empty response."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("Порожній запит до Gemini.")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("Не задано модель Gemini.")
    if isinstance(max_output_tokens, bool) or int(max_output_tokens) < 1:
        raise ValueError("max_output_tokens має бути додатним числом.")
    if client is None:
        raise RuntimeError("Не налаштовано GEMINI_API_KEY; генерацію коду зупинено.")

    attempts = max(1, int(retries) + 1)
    last_error = None
    for attempt in range(1, attempts + 1):
        # Budget reservation and its durable persistence are deliberately
        # outside the provider retry boundary. If the DB callback times out
        # after committing, retrying it could debit the same intended request
        # more than once. A failed/ambiguous debit must stop before Gemini I/O.
        if request_budget is not None:
            remaining = request_budget.get("remaining") if isinstance(request_budget, dict) else None
            if isinstance(remaining, bool) or not isinstance(remaining, int) or remaining < 0:
                raise ValueError("Лічильник запитів Gemini має некоректний формат.")
            if remaining == 0:
                raise RuntimeError("Вичерпано загальний ліміт реальних запитів Gemini для проєкту.")
            request_budget["remaining"] = remaining - 1
            if on_request is not None:
                callback_result = on_request(request_budget["remaining"])
                if hasattr(callback_result, "__await__"):
                    await callback_result

        try:
            response = await asyncio.wait_for(
                client.aio.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        max_output_tokens=int(max_output_tokens)
                    ),
                ),
                timeout=max(1, int(timeout_seconds)),
            )
            content = getattr(response, "text", None)
            if not isinstance(content, str) or not content.strip():
                raise RuntimeError("Gemini повернув порожню або некоректну відповідь.")
            finish_reason, usage = _response_metadata(response)
            if finish_reason == "length" and not return_metadata:
                raise RuntimeError("Gemini обрізав відповідь за лімітом токенів.")
            if return_metadata and finish_reason is None:
                raise RuntimeError(
                    "Gemini не надав метадані завершення; відповідь відхилено."
                )
            if finish_reason not in (None, "STOP", "length"):
                raise RuntimeError(
                    "Gemini завершив генерацію з неприйнятною причиною "
                    f"({finish_reason}); часткову відповідь відхилено."
                )
            if return_metadata:
                return {
                    "content": content,
                    "finish_reason": finish_reason,
                    "usage": usage,
                }
            return content.strip()
        except Exception as error:
            last_error = error
            if not _is_transient_error(error) or attempt >= attempts:
                raise
            provider_delay = _retry_after_seconds(error)
            if provider_delay is not None:
                delay = provider_delay
            else:
                delay = min(45, (2 ** (attempt - 1)) + random.uniform(0.25, 1.5))
            await asyncio.sleep(delay)
    raise RuntimeError(
        f"Gemini недоступний після {attempts} спроб "
        f"({type(last_error).__name__ if last_error else 'UnknownError'})."
    )
