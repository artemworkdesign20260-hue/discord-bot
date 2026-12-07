"""Negation-aware platform intent detection for generated software bots."""
import re


def _has_positive_platform_mention(task: str, aliases: tuple[str, ...]) -> bool:
    """Ignore platform names explicitly negated or excluded in nearby wording."""
    text = (task or "").casefold()
    negative_prefix = re.compile(
        r"(?:\bnot\b|\bno\b|\bwithout\b|\bexclude\w*\b|\bavoid\w*\b|"
        r"\bне\b|\bбез\b|\bне\s+потріб\w*\b|\bне\s+використов\w*\b)"
    )
    negative_suffix = re.compile(
        r"^(?:\s|[,;:!?-]){0,8}(?:not\b|не\b|не\s+потріб\w*|"
        r"не\s+використов\w*|не\s+підтримув\w*)"
    )
    for alias in aliases:
        for match in re.finditer(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", text):
            before = text[max(0, match.start() - 48):match.start()]
            after = text[match.end():match.end() + 40]
            if negative_prefix.search(re.split(r"[.;,!?]\s*", before)[-1]):
                continue
            if negative_suffix.search(after):
                continue
            return True
    return False


def detect_bot_platform(task: str, *, bot2: bool = False) -> str:
    """Return Discord, Telegram, or generic software intent without negation false positives."""
    # WhatsApp exclusion has priority over the Bot 2 shortcut. A request
    # mentioning Bot 2 must never bypass the explicitly unsupported platform.
    whatsapp_requested = _has_positive_platform_mention(
        task, ("whatsapp", "whats app", "ватсап", "вотсап")
    )
    if whatsapp_requested:
        return "WhatsApp"

    # Positive unsupported-platform requests must not be hidden by the
    # Bot 2 shortcut. Negated mentions (e.g. "without Telegram") remain safe.
    whatsapp_requested = _has_positive_platform_mention(
        task, ("whatsapp", "whats app", "ватсап", "вотсап")
    )
    if whatsapp_requested:
        return "WhatsApp"
    telegram_requested = _has_positive_platform_mention(task, ("telegram", "телеграм"))
    if telegram_requested:
        return "Telegram"

    if bot2 or any(
        re.search(pattern, (task or "").casefold())
        for pattern in (
            r"\bbot\s*[-#]?\s*2\b",
            r"\bбот\s*[-#]?\s*2\b",
            r"\bsecond\s+discord\s+bot\b",
            r"\bдругий\s+discord\s+бот\b",
        )
    ):
        return "Discord"

    discord_requested = _has_positive_platform_mention(task, ("discord",))
    if discord_requested:
        return "Discord"
    return "Software bot"


def is_website_project(task: str) -> bool:
    """Identify explicit website requests so Grox can keep its Discord-bot-only scope."""
    return _has_positive_platform_mention(
        task,
        ("website", "web site", "landing page", "landing", "сайт", "вебсайт", "лендинг"),
    )
