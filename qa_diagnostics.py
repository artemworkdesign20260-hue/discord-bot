"""Safe diagnostics for website QA output."""
from urllib.parse import urlsplit


def safe_qa_url(value: str) -> str:
    """Return only an HTTP(S) origin; paths, credentials, queries and fragments may contain secrets."""
    if not isinstance(value, str) or not value.strip():
        return "[URL приховано]"
    try:
        parsed = urlsplit(value.strip())
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return "[URL приховано]"
        hostname = parsed.hostname
        if ":" in hostname and not hostname.startswith("["):
            hostname = f"[{hostname}]"
        port = parsed.port
        authority = f"{hostname}:{port}" if port is not None else hostname
        return f"{parsed.scheme.lower()}://{authority}"
    except (TypeError, ValueError):
        return "[URL приховано]"
