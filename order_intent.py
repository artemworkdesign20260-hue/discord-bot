"""Conservative intent detection for owner-created project orders."""
import re


_ORDER_INTENT_PATTERNS = (
    # English creation and procurement language.
    r"\b(?:create|build|make|develop|write|program|generate|deploy|"
    r"need|want|looking\s+for|order)\b",
    # Ukrainian creation and procurement language, including common inflections.
    r"\b(?:створи\w*|зроби\w*|розроби\w*|запрограмуй\w*|"
    r"згенеруй\w*|потріб\w*|хоч\w*|треб\w*|замов\w*)\b",
    # Explicit Bot 2 requests are a recognizable project-intake prefix.
    r"\bbot\s*2\s*:",
    r"\bбот\s*2\s*:",
    # Common noun-first request forms.
    r"\b(?:discord\s+)?bot\s+(?:for|that|which|to)\b",
    r"\bбот\w*\s+(?:для|який|яка|яке|що|щоб)\b",
)


def has_order_intent(text: str) -> bool:
    """Return true only when the text contains an explicit project request."""
    normalized = (text or "").casefold()
    return any(re.search(pattern, normalized, re.IGNORECASE) for pattern in _ORDER_INTENT_PATTERNS)
