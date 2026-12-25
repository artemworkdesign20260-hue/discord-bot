"""Gemini Developer API adapter for Grox code-generation tasks."""
import asyncio
import random
import re

from google.genai import types


_TRANSIENT_MARKERS = (
    "rate limit", "resource exhausted", "unavailable", "temporarily",
    "deadline", "timeout", "overloaded", "service unavailable", "high demand",
)
_TRANSIENT_STATUS_PATTERN = re.compile(r"(?<!\d)(?:408|425|429|500|502|503|504)(?!\d)")


def _is_transient_error(error: Exception) -> bool:
    message = str(error).lower()
    return bool(_TRANSIENT_STATUS_PATTERN.search(message)) or any(
        marker in message for marker in _TRANSIENT_MARKERS
    ) or isinstance(error, (asyncio.TimeoutError, OSError))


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
            delay = min(45, (2 ** (attempt - 1)) + random.uniform(0.25, 1.5))
            await asyncio.sleep(min(90, delay))
    raise RuntimeError(
        f"Gemini недоступний після {attempts} спроб "
        f"({type(last_error).__name__ if last_error else 'UnknownError'})."
    )
