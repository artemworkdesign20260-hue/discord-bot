"""Shared validation for OpenAI-compatible completion finish reasons."""


_SUPPORTED_FINISH_REASONS = frozenset({"stop", "length"})


def ensure_supported_finish_reason(finish_reason, stage):
    """Reject filtered, tool-call, missing, and unknown completion endings."""
    if finish_reason not in _SUPPORTED_FINISH_REASONS:
        raise RuntimeError(
            "AI-провайдер завершив "
            f"{stage} з непідтримуваною причиною '{finish_reason}'. "
            "Неповний або відфільтрований результат не буде використано; проєкт не опубліковано."
        )
