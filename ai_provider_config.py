"""Configuration and request construction for Grox AI providers."""

ZAI_FREE_MODEL = "glm-4.7-flash"
ZAI_API_BASE_URL = "https://api.z.ai/api/paas/v4"
GROQ_API_BASE_URL = "https://api.groq.com/openai/v1"


def resolve_ai_provider_settings(env):
    """Return a validated provider and model without silently switching providers."""
    provider = str(env.get("AI_PROVIDER", "zai")).strip().lower()
    if provider not in {"zai", "groq"}:
        raise ValueError("AI_PROVIDER must be 'zai' or 'groq'.")

    if provider == "zai":
        model = str(env.get("ZAI_MODEL", ZAI_FREE_MODEL)).strip() or ZAI_FREE_MODEL
        if model != ZAI_FREE_MODEL:
            raise ValueError(
                f"Only {ZAI_FREE_MODEL} is allowed for the free Z.ai configuration."
            )
    else:
        model = str(env.get("GROQ_MODEL", "openai/gpt-oss-120b")).strip()
        if not model:
            raise ValueError("GROQ_MODEL must not be empty.")

    return provider, model


def build_chat_completion_request(provider, model, prompt, max_output_tokens, api_key):
    """Build the exact OpenAI-compatible HTTP request for the selected provider."""
    provider = str(provider).strip().lower()
    if provider not in {"zai", "groq"}:
        raise ValueError("Unsupported AI provider.")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("AI model must not be empty.")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("AI prompt must not be empty.")
    if not isinstance(api_key, str) or not api_key.strip():
        raise ValueError("AI API key must not be empty.")
    try:
        token_limit = int(max_output_tokens)
    except (TypeError, ValueError) as error:
        raise ValueError("max_output_tokens must be a positive integer.") from error
    if token_limit < 1:
        raise ValueError("max_output_tokens must be a positive integer.")

    if provider == "zai":
        if model != ZAI_FREE_MODEL:
            raise ValueError(f"Only {ZAI_FREE_MODEL} is allowed for Z.ai.")
        endpoint = f"{ZAI_API_BASE_URL}/chat/completions"
        token_field = "max_tokens"
        token_limit = max(256, token_limit)
    else:
        endpoint = f"{GROQ_API_BASE_URL}/chat/completions"
        token_field = "max_completion_tokens"

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        token_field: token_limit,
    }
    if provider == "zai":
        # GLM-4.7-Flash supports explicit turn-level thinking control.
        # Keep reasoning enabled for Grox's multi-step requirements and code tasks.
        payload["thinking"] = {"type": "enabled"}
    return endpoint, headers, payload


def is_retryable_provider_status(provider, status):
    """Return whether retrying the same request is appropriate for a provider."""
    provider = str(provider).strip().lower()
    if provider not in {"zai", "groq"}:
        return False
    if isinstance(status, bool) or not isinstance(status, int):
        return False
    # An oversized Z.ai request will remain oversized if retried unchanged.
    if provider == "zai" and status == 413:
        return False
    return status in {408, 413, 425, 429, 500, 502, 503, 504}
