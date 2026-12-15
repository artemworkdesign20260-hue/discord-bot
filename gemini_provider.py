"""Gemini Developer API adapter used by Grox.

The adapter keeps provider retries, timeout handling, truncation detection,
and response metadata separate from Discord workflow code.
"""
import asyncio
import random
import re

from google.genai import types


_TRANSIENT_MARKERS = (
    "rate limit",
    "resource exhausted",
    "unavailable",
    "temporarily",
    "deadline",
    "timeout",
    "overloaded",
    "service unavailable",
    "high demand",
)


def _is_transient_error(error: Exception) -> bool:
    message = str(error).lower()
    if re.search(r"\\b(408|425|429|500|502|503|504)\\b", message):
        return True
    return any(marker in message for marker in _TRANSIENT_MARKERS) or isinstance(
        error, (asyncio.TimeoutError, OSError)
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
        for output_key, input_key in (
            ("prompt_token_count", "prompt_token_count"),
            ("candidates_token_count", "candidates_token_count"),
            ("total_token_count", "total_token_count"),
        ):
            value = getattr(usage_metadata, input_key, None)
            if value is not None:
                usage[output_key] = value

    is_truncated = str(finish_reason).upper() in {
        "MAX_TOKENS",
        "FINISHREASON.MAX_TOKENS",
    }
    return ("length" if is_truncated else finish_reason), usage, is_truncated


async def generate_gemini_text(
    client,
    model: str,
    prompt: str,
    max_output_tokens: int,
    *,
    retries: int = 4,
    timeout_seconds: int = 180,
    return_metadata: bool = False,
):
    """Generate text with bounded retries and explicit truncation handling."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("Порожній запит до Gemini.")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("Не задано модель Gemini.")
    if isinstance(max_output_tokens, bool) or int(max_output_tokens) < 1:
        raise ValueError("max_output_tokens має бути додатним числом.")

    attempts = max(1, int(retries) + 1)
    last_error = None

    for attempt in range(1, attempts + 1):
        try:
            response = await asyncio.wait_for(
                client.aio.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        max_output_tokens=int(max_output_tokens)
                    ),
                ),
                timeout=timeout_seconds,
            )
            if response is None:
                raise RuntimeError("Gemini повернув порожню відповідь.")

            content = getattr(response, "text", None)
            if not isinstance(content, str) or not content.strip():
                raise RuntimeError("Gemini повернув порожню або некоректну відповідь.")

            finish_reason, usage, is_truncated = _response_metadata(response)
            if is_truncated and not return_metadata:
                raise RuntimeError(
                    "Gemini обрізав відповідь за лімітом токенів; "
                    "неповний результат відхилено."
                )

            if return_metadata:
                return {
                    "content": content.strip(),
                    "finish_reason": finish_reason,
                    "usage": usage,
                }
            return content.strip()

        except Exception as error:
            last_error = error
            if not _is_transient_error(error) or attempt >= attempts:
                raise
            delay = min(60, (2 ** (attempt - 1)) + random.uniform(0.5, 2.0))
            retry_match = re.search(
                r"(?:try again in|retry after)\\s*([0-9]+(?:\\.[0-9]+)?)\\s*s",
                str(error),
                re.IGNORECASE,
            )
            if retry_match:
                delay = max(delay, float(retry_match.group(1)) + 0.5)
            await asyncio.sleep(min(120, delay))

    raise RuntimeError(
        f"Gemini тимчасово недоступний після {attempts} спроб "
        f"({type(last_error).__name__ if last_error else 'UnknownError'})."
    )
