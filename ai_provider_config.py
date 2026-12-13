"""Configuration helpers for the Grox AI provider."""

ZAI_FREE_MODEL = "glm-4.7-flash"


def resolve_ai_provider_settings(env):
    """Return a validated provider and model without silently switching providers."""
    provider = str(env.get("AI_PROVIDER", "groq")).strip().lower()
    if provider not in {"zai", "groq"}:
        raise ValueError("AI_PROVIDER must be 'zai' or 'groq'.")

    if provider == "zai":
        model = str(env.get("ZAI_MODEL", ZAI_FREE_MODEL)).strip() or ZAI_FREE_MODEL
        if model != ZAI_FREE_MODEL:
            raise ValueError(
                f"Only {ZAI_FREE_MODEL} is allowed for the free Z.ai configuration."
            )
    else:
        model = str(env.get("GROQ_MODEL", "llama-3.3-70b-versatile")).strip()
        if not model:
            raise ValueError("GROQ_MODEL must not be empty.")

    return provider, model
