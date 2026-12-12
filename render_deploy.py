"""Pure helpers for constructing and validating Render service requests."""
import re
from pathlib import PurePosixPath
from urllib.parse import urlsplit


_ALLOWED_GENERATED_ENV = {
    "DISCORD_TOKEN",
    "GROQ_API_KEY",
    "BOT2_MODE",
    "BOT2_MIN_GUILD_MEMBERS",
    "DATABASE_URL",
}



class RenderServiceCreationError(RuntimeError):
    """Render creation failure with an explicit service-creation certainty flag."""

    def __init__(self, message: str, *, creation_uncertain: bool):
        super().__init__(message)
        self.creation_uncertain = bool(creation_uncertain)


def render_creation_outcome_uncertain(status: int) -> bool:
    """Treat timeouts, rate limits, and server errors as potentially ambiguous."""
    return status in {408, 429} or status >= 500


def normalize_discord_token(value: str | None) -> str | None:
    """Trim accidental whitespace and treat an empty Discord token as missing."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError("Discord token must be a string.")
    normalized = value.strip()
    return normalized or None


def validate_bot2_storage(is_bot2_service: bool, database_url: str | None) -> None:
    """Require a real PostgreSQL connection URL before deploying Bot 2."""
    if not is_bot2_service:
        return
    if not isinstance(database_url, str) or not database_url.strip():
        raise ValueError(
            "Bot 2 requires a dedicated persistent PostgreSQL DATABASE_URL."
        )
    try:
        parsed = urlsplit(database_url.strip())
    except ValueError as error:
        raise ValueError(
            "Bot 2 DATABASE_URL must be a valid PostgreSQL connection URL."
        ) from error
    if (
        parsed.scheme not in {"postgres", "postgresql"}
        or not parsed.hostname
        or parsed.path in {"", "/"}
    ):
        raise ValueError(
            "Bot 2 DATABASE_URL must use postgres:// or postgresql:// "
            "and include a database name."
        )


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
    if not root.parts or root.is_absolute() or any(part in {"", ".", ".."} for part in root.parts) or "\\" in root_dir:
        raise ValueError("Некоректний rootDir для Render.")

    supplied = extra_env or {}
    if not isinstance(supplied, dict):
        raise ValueError("Render env має бути словником.")
    unknown = set(supplied) - _ALLOWED_GENERATED_ENV
    if unknown:
        raise ValueError("Заборонені змінні середовища: " + ", ".join(sorted(unknown)))
    if any(not isinstance(value, str) for value in supplied.values()):
        raise ValueError("Усі значення Render env мають бути рядками.")
    bot2_env_keys = {"BOT2_MODE", "BOT2_MIN_GUILD_MEMBERS", "DATABASE_URL"}
    supplied_bot2_keys = set(supplied) & bot2_env_keys
    if not is_bot2_service and supplied_bot2_keys:
        raise ValueError(
            "Змінні середовища Bot 2 заборонені для звичайних Discord-ботів."
        )
    if is_bot2_service:
        if supplied.get("BOT2_MODE") != "1":
            raise ValueError("Для Bot 2 потрібно явно встановити BOT2_MODE=1.")
        min_members = supplied.get("BOT2_MIN_GUILD_MEMBERS")
        if (
            not isinstance(min_members, str)
            or not re.fullmatch(r"\d{1,7}", min_members)
            or int(min_members) > 1_000_000
        ):
            raise ValueError("BOT2_MIN_GUILD_MEMBERS має бути цілим числом від 0 до 1000000.")
    if "DISCORD_TOKEN" not in supplied:
        raise ValueError("Для Discord-бота потрібен окремий DISCORD_TOKEN.")

    # Normalize credentials and URLs at the final API boundary. Validation
    # must apply to the exact values that are sent to Render, not trimmed
    # temporary copies while the original whitespace is passed through.
    supplied = dict(supplied)
    normalized_token = normalize_discord_token(supplied["DISCORD_TOKEN"])
    if not normalized_token:
        raise ValueError("Для Discord-бота потрібен окремий DISCORD_TOKEN.")
    supplied["DISCORD_TOKEN"] = normalized_token

    if is_bot2_service:
        database_url = supplied.get("DATABASE_URL")
        validate_bot2_storage(True, database_url)
        supplied["DATABASE_URL"] = database_url.strip()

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



def requires_groq_api_key(files: dict[str, str]) -> bool:
    """Detect actual Python reads of GROQ_API_KEY, including assigned aliases."""
    import ast

    for filename, source in files.items():
        if not filename.endswith(".py") or not isinstance(source, str):
            continue
        try:
            tree = ast.parse(source)
        except SyntaxError:
            # Syntax validation is handled elsewhere; fail closed here.
            return True

        os_aliases = {"os"}
        getenv_aliases = set()
        environ_aliases = set()
        environ_get_aliases = set()
        string_constants = {}

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "os":
                        os_aliases.add(alias.asname or "os")
            elif isinstance(node, ast.ImportFrom) and node.module == "os":
                for alias in node.names:
                    if alias.name == "getenv":
                        getenv_aliases.add(alias.asname or "getenv")
                    elif alias.name == "environ":
                        environ_aliases.add(alias.asname or "environ")

        # Resolve simple assignment aliases to a fixed point. This covers
        # patterns such as lookup = os.getenv, env = os.environ, and
        # read_key = env.get, including multi-step alias chains.
        changed = True
        while changed:
            changed = False
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign):
                    value = node.value
                    targets = [target.id for target in node.targets if isinstance(target, ast.Name)]
                elif (
                    isinstance(node, ast.AnnAssign)
                    and isinstance(node.target, ast.Name)
                ):
                    value = node.value
                    targets = [node.target.id]
                elif (
                    isinstance(node, ast.NamedExpr)
                    and isinstance(node.target, ast.Name)
                ):
                    value = node.value
                    targets = [node.target.id]
                else:
                    continue

                if not targets:
                    continue

                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    for target_name in targets:
                        if string_constants.get(target_name) != value.value:
                            string_constants[target_name] = value.value
                            changed = True
                elif isinstance(value, ast.Name):
                    source_name = value.id
                    alias_sets = (
                        (os_aliases, os_aliases),
                        (getenv_aliases, getenv_aliases),
                        (environ_aliases, environ_aliases),
                        (environ_get_aliases, environ_get_aliases),
                    )
                    for source_set, target_set in alias_sets:
                        if source_name in source_set:
                            for target_name in targets:
                                if target_name not in target_set:
                                    target_set.add(target_name)
                                    changed = True
                    if source_name in string_constants:
                        for target_name in targets:
                            if string_constants.get(target_name) != string_constants[source_name]:
                                string_constants[target_name] = string_constants[source_name]
                                changed = True
                elif isinstance(value, ast.Attribute):
                    base = value.value
                    is_os_name = isinstance(base, ast.Name) and base.id in os_aliases
                    is_os_environ = (
                        isinstance(base, ast.Attribute)
                        and base.attr == "environ"
                        and isinstance(base.value, ast.Name)
                        and base.value.id in os_aliases
                    )
                    target_set = None
                    if is_os_name and value.attr == "getenv":
                        target_set = getenv_aliases
                    elif is_os_name and value.attr == "environ":
                        target_set = environ_aliases
                    elif (
                        isinstance(base, ast.Name)
                        and base.id in environ_aliases
                        and value.attr == "get"
                    ) or (is_os_environ and value.attr == "get"):
                        target_set = environ_get_aliases
                    if target_set is not None:
                        for target_name in targets:
                            if target_name not in target_set:
                                target_set.add(target_name)
                                changed = True

        def is_groq_key_expression(expression):
            return (
                isinstance(expression, ast.Constant)
                and expression.value == "GROQ_API_KEY"
            ) or (
                isinstance(expression, ast.Name)
                and string_constants.get(expression.id) == "GROQ_API_KEY"
            )

        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                is_getenv = (
                    isinstance(func, ast.Attribute)
                    and func.attr == "getenv"
                    and isinstance(func.value, ast.Name)
                    and func.value.id in os_aliases
                ) or (
                    isinstance(func, ast.Name)
                    and func.id in getenv_aliases
                )
                is_environ_get = (
                    isinstance(func, ast.Attribute)
                    and func.attr == "get"
                    and (
                        (
                            isinstance(func.value, ast.Attribute)
                            and func.value.attr == "environ"
                            and isinstance(func.value.value, ast.Name)
                            and func.value.value.id in os_aliases
                        )
                        or (
                            isinstance(func.value, ast.Name)
                            and func.value.id in environ_aliases
                        )
                    )
                ) or (
                    isinstance(func, ast.Name)
                    and func.id in environ_get_aliases
                )
                if (is_getenv or is_environ_get) and node.args:
                    if is_groq_key_expression(node.args[0]):
                        return True

            if isinstance(node, ast.Subscript):
                value = node.value
                is_os_environ = (
                    isinstance(value, ast.Attribute)
                    and value.attr == "environ"
                    and isinstance(value.value, ast.Name)
                    and value.value.id in os_aliases
                ) or (
                    isinstance(value, ast.Name)
                    and value.id in environ_aliases
                )
                if is_os_environ and is_groq_key_expression(node.slice):
                    return True

    return False
