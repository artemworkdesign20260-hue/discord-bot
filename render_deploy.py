"""Pure helpers for constructing and validating Render service requests."""
import re
from pathlib import PurePosixPath
from urllib.parse import urlsplit


_ALLOWED_GENERATED_ENV = {
    "DISCORD_TOKEN",
    "GROQ_API_KEY",
    "ZAI_API_KEY",
    "BOT2_MODE",
    "BOT2_MIN_GUILD_MEMBERS",
    "DATABASE_URL",
}



class RenderServiceConflictError(RuntimeError):
    pass


class RenderServiceCreationError(RuntimeError):
    """Render creation failure with an explicit service-creation certainty flag."""

    def __init__(self, message: str, *, creation_uncertain: bool):
        super().__init__(message)
        self.creation_uncertain = bool(creation_uncertain)


def render_creation_outcome_uncertain(status: int) -> bool:
    """Treat timeouts, rate limits, and server errors as potentially ambiguous."""
    return status in {408, 409, 429} or status >= 500


def is_permanent_render_api_error(status: int) -> bool:
    """Identify Render API responses that will not improve by polling again."""
    return (
        isinstance(status, int)
        and not isinstance(status, bool)
        and status in {400, 401, 403, 404, 422}
    )


def validate_dedicated_provider_key(
    generated_key: str,
    grox_key: str | None,
    variable_name: str,
) -> str:
    """Reject accidentally reusing Grox's own provider credential in a generated bot."""
    if not isinstance(generated_key, str) or not generated_key.strip():
        raise ValueError(f"{variable_name} for the generated bot is missing.")
    normalized = generated_key.strip()
    if isinstance(grox_key, str) and grox_key.strip() and normalized == grox_key.strip():
        raise ValueError(f"Generated bot {variable_name} must be a dedicated key, not Grox's own key.")
    return normalized


def normalize_discord_token(value: str | None) -> str | None:
    """Trim accidental whitespace and treat an empty Discord token as missing."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError("Discord token must be a string.")
    normalized = value.strip()
    return normalized or None


def validate_bot2_storage(
    is_bot2_service: bool,
    database_url: str | None,
    grox_database_url: str | None = None,
) -> None:
    """Require a PostgreSQL database dedicated to Bot 2, not Grox itself."""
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

    if isinstance(grox_database_url, str) and grox_database_url.strip():
        try:
            grox = urlsplit(grox_database_url.strip())
            bot2_identity = (
                parsed.hostname.casefold(),
                parsed.port or 5432,
                parsed.username,
                parsed.password,
                parsed.path.rstrip("/"),
            )
            grox_identity = (
                grox.hostname.casefold() if grox.hostname else None,
                grox.port or 5432,
                grox.username,
                grox.password,
                grox.path.rstrip("/"),
            )
        except ValueError as error:
            raise ValueError(
                "Database URLs must be valid PostgreSQL connection URLs."
            ) from error
        if bot2_identity == grox_identity:
            raise ValueError(
                "Bot 2 DATABASE_URL must not point to Grox's own database."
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
    if (
        len(root.parts) != 2
        or root.is_absolute()
        or root.parts[0] != "generated_projects"
        or any(part in {"", ".", ".."} for part in root.parts)
        or "\\" in root_dir
        or ".git" in {part.casefold() for part in root.parts}
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", root.parts[-1])
    ):
        raise ValueError("Некоректний або захищений rootDir для Render.")

    if not isinstance(branch, str) or branch.strip() != branch:
        raise ValueError("Некоректна GitHub branch для Render.")
    branch_parts = branch.split("/")
    if (
        len(branch_parts) < 2
        or any(
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", part)
            or ".." in part
            or part.endswith(".")
            or part.endswith(".lock")
            for part in branch_parts
        )
        or branch_parts[-1] != root.parts[-1]
    ):
        raise ValueError("Гілка GitHub не відповідає каталогу цього проєкту.")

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


def _normalize_github_repository(value: str) -> str | None:
    """Normalize GitHub HTTPS/SSH repository URLs to owner/name."""
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    if value.startswith("git@github.com:"):
        path = value.split(":", 1)[1]
    else:
        parsed = urlsplit(value if "://" in value else "https://github.com/" + value)
        if parsed.hostname and parsed.hostname.lower() != "github.com":
            return None
        path = parsed.path.lstrip("/")
    path = path.removesuffix(".git").strip("/")
    parts = path.split("/")
    if len(parts) != 2 or not all(parts):
        return None
    return "/".join(part.casefold() for part in parts)


def find_existing_render_service(
    data,
    *,
    service_name: str,
    owner_id: str,
    repo: str,
    branch: str,
    root_dir: str,
) -> dict | None:
    """Find one exact service and verify its ownership and source configuration.

    Render's list endpoint wraps each service as {"service": ..., "cursor": ...}.
    A same-name service with different configuration is a conflict, never a match.
    """
    if isinstance(data, list):
        records = data
    elif isinstance(data, dict):
        records = data.get("services") or data.get("items") or []
        if not records and ("service" in data or "id" in data):
            records = [data]
    else:
        raise RuntimeError("Render service list has an unexpected response shape.")

    if not isinstance(records, list):
        raise RuntimeError("Render service list has an unexpected response shape.")

    named = []
    for record in records:
        if not isinstance(record, dict):
            continue
        service = record.get("service", record)
        if isinstance(service, dict) and service.get("name") == service_name:
            named.append(service)

    if not named:
        return None
    if len(named) != 1:
        raise RenderServiceConflictError("Multiple Render services use the expected service name.")

    service = named[0]
    expected_repo = _normalize_github_repository(repo)
    actual_repo = _normalize_github_repository(service.get("repo"))
    if (
        not isinstance(service.get("id"), str)
        or not service.get("id").strip()
        or service.get("ownerId") != owner_id
        or service.get("type") != "web_service"
        or actual_repo is None
        or actual_repo != expected_repo
        or service.get("branch") != branch
        or service.get("rootDir") != root_dir
    ):
        raise RenderServiceConflictError(
            "A Render service with this name exists, but its owner or source configuration differs."
        )
    return service



def requires_environment_api_key(files: dict[str, str], variable_name: str) -> bool:
    """Detect Python reads of a named API-key environment variable."""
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
        getattr_aliases = {"getattr"}
        string_constants = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        string_constants[target.id] = node.value.value
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                string_constants[node.target.id] = node.value.value

        def is_key_expression(expression):
            return (
                isinstance(expression, ast.Constant)
                and expression.value == variable_name
            ) or (
                isinstance(expression, ast.Name)
                and string_constants.get(expression.id) == variable_name
            )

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
            elif isinstance(node, ast.ImportFrom) and node.module == "builtins":
                for alias in node.names:
                    if alias.name == "getattr":
                        getattr_aliases.add(alias.asname or "getattr")

        # Resolve aliases such as env = os.environ, read_env = os.getenv,
        # including chains (first = env; second = first).
        alias_assignments = [
            node for node in ast.walk(tree)
            if isinstance(node, (ast.Assign, ast.AnnAssign))
        ]
        for _ in range(len(alias_assignments) + 1):
            aliases_changed = False
            for assignment in alias_assignments:
                value = assignment.value
                targets = (
                    assignment.targets
                    if isinstance(assignment, ast.Assign)
                    else [assignment.target]
                )
                alias_kind = None
                if (
                    isinstance(value, ast.Call)
                    and isinstance(value.func, ast.Name)
                    and value.func.id in getattr_aliases
                    and len(value.args) >= 2
                    and isinstance(value.args[1], ast.Constant)
                    and isinstance(value.args[1].value, str)
                ):
                    owner, attribute = value.args[0], value.args[1].value
                    if attribute == "getenv" and isinstance(owner, ast.Name) and owner.id in os_aliases:
                        alias_kind = "getenv"
                    elif attribute == "get" and (
                        (isinstance(owner, ast.Attribute) and owner.attr == "environ"
                         and isinstance(owner.value, ast.Name) and owner.value.id in os_aliases)
                        or (isinstance(owner, ast.Name) and owner.id in environ_aliases)
                    ):
                        alias_kind = "getenv"
                elif isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name):
                    if value.attr == "environ" and value.value.id in os_aliases:
                        alias_kind = "environ"
                    elif value.attr == "getenv" and value.value.id in os_aliases:
                        alias_kind = "getenv"
                elif isinstance(value, ast.Name):
                    if value.id in os_aliases:
                        alias_kind = "os_module"
                    elif value.id in getattr_aliases:
                        alias_kind = "getattr"
                    elif value.id in environ_aliases:
                        alias_kind = "environ"
                    elif value.id in getenv_aliases:
                        alias_kind = "getenv"
                if alias_kind:
                    target_sets = {
                        "os_module": os_aliases,
                        "environ": environ_aliases,
                        "getenv": getenv_aliases,
                        "getattr": getattr_aliases,
                    }
                    target_set = target_sets[alias_kind]
                    for target in targets:
                        if isinstance(target, ast.Name) and target.id not in target_set:
                            target_set.add(target.id)
                            aliases_changed = True
            if not aliases_changed:
                break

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
                )
                if is_getenv or is_environ_get:
                    first = node.args[0] if node.args else next(
                        (keyword.value for keyword in node.keywords if keyword.arg == "key"),
                        None,
                    )
                    if first is not None and is_key_expression(first):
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
                key = node.slice
                if is_os_environ and is_key_expression(key):
                    return True
    return False


def requires_groq_api_key(files: dict[str, str]) -> bool:
    """Detect actual Python reads of GROQ_API_KEY."""
    return requires_environment_api_key(files, "GROQ_API_KEY")


def requires_zai_api_key(files: dict[str, str]) -> bool:
    """Detect actual Python reads of ZAI_API_KEY."""
    return requires_environment_api_key(files, "ZAI_API_KEY")
