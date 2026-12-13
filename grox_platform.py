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
        r"^(?:\\s|[,;:!?-]){0,8}(?:not\\b|не\\b|не\\s+треба\\b|"
        r"не\\s+потріб\\w*|не\\s+використов\\w*|не\\s+підтримув\\w*|"
        r"не\\s+(?:додава\\w*|роби\\w*|створюй\\w*)|"
        r"(?:is|are)\\s+not\\s+(?:needed|required|wanted|supported|included)\\b|"
        r"(?:isn['’]?t|aren['’]?t)\\s+(?:needed|required|wanted|supported|included)\\b|"
        r"don['’]?t\\s+(?:add|include|use|support)\\w*|"
        r"do\\s+not\\s+(?:add|include|use|support)\\w*)"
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
    # Unsupported platform requests must never be hidden by the Bot 2 shortcut.
    whatsapp_requested = _has_positive_platform_mention(
        task, ("whatsapp", "whats app", "ватсап", "вотсап")
    )
    if whatsapp_requested:
        return "WhatsApp"

    # Negated mentions (e.g. "without Telegram") remain safe.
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
    """Identify website-building requests without blocking Bot 2's website-lead search."""
    text = (task or "").casefold()
    is_bot2 = re.search(
        r"(?<!\w)(?:bot|бот)\s*[-#]?\s*2(?!\w)|"
        r"(?<!\w)(?:second\s+discord\s+bot|другий\s+discord\s+бот)(?!\w)",
        text,
    ) is not None
    lead_finding_context = re.search(
        r"\b(?:leads?|prospects?|potential\s+clients?|client\s+requests?|"
        r"requests?|looking\s+for|need|find\s+clients?|"
        r"заявк\w*|лід\w*|потенційн\w+\s+клієнт\w*|"
        r"шука\w*\s+клієнт\w*|потріб\w*\s+сайт)\b",
        text,
    ) is not None
    explicit_website_build = re.search(
        r"\b(?:create|build|develop|make|deploy|implement|створи|зроби|розроби)\s+"
        r"(?:(?:me|us|a|an|the|new|мені|нам|новий|нову)\s+){0,3}"
        r"(?:website|web\s+site|web\s+app|web\s+application|landing\s+page|"
        r"сайт|вебсайт|вебзастосунок|вебдодаток|лендинг)\b",
        text,
    ) is not None
    if is_bot2 and lead_finding_context and not explicit_website_build:
        return False

    # A Discord bot may legitimately integrate with an existing website
    # (monitor its status, read public updates, or consume an API). Mentioning
    # a website is not itself a request to build one. Keep explicit website
    # dashboards as unsupported web deliverables.
    has_bot_request = re.search(
        r"\b(?:discord[\s-]*)?(?:bot|бот)\w*\b",
        text,
    ) is not None
    has_website_dashboard = re.search(
        r"\b(?:website|web)\s+dashboard\b|"
        r"\b(?:dashboard|панел\w*)\s+(?:for|на)\s+"
        r"(?:the\s+)?(?:website|web|сайт)",
        text,
    ) is not None
    if has_bot_request and not explicit_website_build and not has_website_dashboard:
        return False

    return _has_positive_platform_mention(
        task,
        (
            "website", "web site", "web app", "web-app", "web application",
            "web dashboard", "landing page", "landing", "сайт", "вебсайт",
            "вебзастосунок", "вебдодаток", "веб-додаток", "лендинг",
        ),
    )
