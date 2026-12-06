"""Pure helpers for constructing and validating Render service requests."""
import re
from pathlib import PurePosixPath


_ALLOWED_GENERATED_ENV = {
    "DISCORD_TOKEN",
    "GROQ_API_KEY",
    "BOT2_MODE",
    "BOT2_MIN_GUILD_MEMBERS",
    "DATABASE_URL",
}


def build_render_service_payload(
    *,
    service_name: str,
    owner_id: str,
    repo: str,
    branch: str,
    root_dir: str,
    extra_env: dict[str, str] | None = None,
    is_bot2_service: bool = False,
) -> dict:
    """Build the exact Render API payload; reject unsafe paths and env keys."""
    if not isinstance(service_name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{2,62}", service_name):
        raise ValueError("Некоректна назва Render-сервісу.")
    if not isinstance(owner_id, str) or not owner_id.strip():
        raise ValueError("Render ownerId відсутній.")
    if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError("Некоректний GitHub repository.")
    if not isinstance(branch, str) or not branch.strip() or branch.startswith("-"):
        raise ValueError("Некоректна GitHub branch.")
    if not isinstance(root_dir, str) or not root_dir.strip():
        raise ValueError("Каталог проєкту порожній.")
    root = PurePosixPath(root_dir)
    if root.is_absolute() or any(part in {"", ".", ".."} for part in root.parts) or "\\" in root_dir:
        raise ValueError("Некоректний rootDir для Render.")

    supplied = extra_env or {}
    if not isinstance(supplied, dict):
        raise ValueError("Render env має бути словником.")
    unknown = set(supplied) - _ALLOWED_GENERATED_ENV
    if unknown:
        raise ValueError("Заборонені змінні середовища: " + ", ".join(sorted(unknown)))
    if "DISCORD_TOKEN" not in supplied or not isinstance(supplied["DISCORD_TOKEN"], str) or not supplied["DISCORD_TOKEN"]:
        raise ValueError("Для Discord-бота потрібен окремий DISCORD_TOKEN.")
    if any(not isinstance(value, str) for value in supplied.values()):
        raise ValueError("Усі значення Render env мають бути рядками.")

    env_vars = [{"key": "PORT", "value": "10000"}]
    env_vars.extend(
        {"key": key, "value": value}
        for key, value in sorted(supplied.items())
        if value
    )

    return {
        "type": "web_service",
        "name": service_name,
        "ownerId": owner_id,
        "repo": f"https://github.com/{repo}.git",
        "branch": branch,
        "rootDir": root_dir,
        "envVars": env_vars,
        "serviceDetails": {
            "runtime": "python",
            "plan": "free",
            "region": "frankfurt",
            "healthCheckPath": "/health" if is_bot2_service else "/",
            "envSpecificDetails": {
                "buildCommand": "pip install -r requirements.txt",
                "startCommand": "python main.py",
            },
        },
    }


def normalize_render_service_response(data, service_name: str) -> dict:
    """Normalize documented/observed Render response wrappers without guessing IDs."""
    if isinstance(data, list):
        service = data[0] if data and isinstance(data[0], dict) else {}
    elif isinstance(data, dict):
        service = data.get("service", data)
        if isinstance(service, list):
            service = service[0] if service and isinstance(service[0], dict) else {}
    else:
        service = {}

    if not isinstance(service, dict):
        raise RuntimeError("Render API повернув неочікувану відповідь сервісу.")
    service_id = service.get("id")
    if not isinstance(service_id, str) or not service_id.strip():
        raise RuntimeError("Render створив відповідь без ID сервісу; результат потрібно перевірити в Dashboard.")

    details = service.get("serviceDetails")
    if not isinstance(details, dict):
        details = {}
    url = service.get("url") or details.get("url")
    if url is not None and (
        not isinstance(url, str)
        or not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]+)?", url.rstrip("/"))
    ):
        raise RuntimeError("Render повернув некоректний URL сервісу.")

    return {
        "id": service_id,
        "url": url.rstrip("/") if isinstance(url, str) else None,
        "name": service.get("name", service_name),
    }
