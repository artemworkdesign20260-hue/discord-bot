"""Pure helpers for constructing and validating Render service requests."""
import hashlib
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
    """Treat conflicts, timeouts, rate limits, and server errors as potentially ambiguous."""
    # HTTP 409 can mean the named service already exists after an earlier
    # create succeeded but its response was lost. Reconcile exact identity
    # before releasing the Discord token reservation.
    return status in {408, 409, 429} or status >= 500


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
    root_parts = root_dir.split("/")
    root = PurePosixPath(root_dir)
    if not root.parts or root.is_absolute() or any(part in {"", ".", ".."} for part in root_parts) or "\\" in root_dir:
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
        # Generated branches must never deploy a later, untested commit.
        # Grox creates the service only after the exact project SHA passes
        # the isolated sandbox; future changes require a new explicit gate.
        "autoDeploy": "no",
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


def render_service_url_matches_name(url: str, service_name: str) -> bool:
    """Accept only the canonical HTTPS hostname assigned to this generated Render service."""
    if (
        not isinstance(url, str)
        or not isinstance(service_name, str)
        or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", service_name)
    ):
        return False
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and parsed.hostname == f"{service_name}.onrender.com"
        and port in (None, 443)
        and parsed.username is None
        and parsed.password is None
        and parsed.path in ("", "/")
        and not parsed.query
        and not parsed.fragment
    )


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
    service_id = service_id.strip()

    returned_name = service.get("name")
    if returned_name is not None and returned_name != service_name:
        raise RuntimeError(
            "Render повернув сервіс з іншою назвою; результат потрібно перевірити через reconciliation."
        )

    details = service.get("serviceDetails")
    if not isinstance(details, dict):
        details = {}
    url = service.get("url") or details.get("url")
    if url is not None and not render_service_url_matches_name(url, service_name):
        raise RuntimeError(
            "Render повернув URL, що не відповідає канонічному домену цього сервісу."
        )

    return {
        "id": service_id,
        "url": url.rstrip("/") if isinstance(url, str) else None,
        "name": returned_name if returned_name is not None else service_name,
    }



def select_render_service_candidate(listed, service_name: str) -> dict | None:
    """Select exactly one service with the requested name from Render's list response."""
    if not isinstance(listed, list):
        raise RuntimeError("Render reconciliation list returned an unexpected payload.")

    matches = []
    for item in listed:
        if not isinstance(item, dict):
            continue
        candidate = item.get("service", item)
        if isinstance(candidate, dict) and candidate.get("name") == service_name:
            matches.append(candidate)

    if not matches:
        return None
    if len(matches) != 1:
        raise RuntimeError("Render reconciliation found multiple services with the same exact name.")
    return matches[0]


def render_recovery_payload_updates(
    service_id: str, service_url: str | None, *, service_name: str
) -> dict:
    """Build only valid recovery fields; never pass SQL NULL into jsonb_set."""
    if not isinstance(service_id, str) or not service_id.strip():
        raise ValueError("A recovered Render service ID is required.")
    # This state means the existing Render service was found and linked,
    # but its runtime readiness still needs a separate verification step.
    updates = {
        "render_service_id": service_id.strip(),
        "status": "DEPLOYMENT_RECOVERED",
    }
    if isinstance(service_url, str) and service_url.strip():
        normalized_url = service_url.strip().rstrip("/")
        if not render_service_url_matches_name(normalized_url, service_name):
            raise ValueError("Recovered Render URL does not match the exact service name.")
        updates["deployment_url"] = normalized_url
    return updates


def render_owner_id_from_response(data) -> str | None:
    """Select the same first Render workspace for creation and recovery."""
    if isinstance(data, list):
        owners = data
    elif isinstance(data, dict):
        owners = data.get("owners") or data.get("items") or []
    else:
        owners = []

    if not owners or not isinstance(owners[0], dict):
        return None

    first_owner = owners[0]
    nested_owner = first_owner.get("owner")
    owner_id = (
        nested_owner.get("id")
        if isinstance(nested_owner, dict)
        else None
    ) or first_owner.get("id")

    if not isinstance(owner_id, str) or not owner_id.strip():
        return None
    return owner_id.strip()


def render_recovery_operation_matches(
    operation: dict,
    *,
    expected_identity: dict,
) -> bool:
    """Require a durable, exact Render operation before startup can link a service."""
    if not isinstance(operation, dict) or not isinstance(expected_identity, dict):
        return False
    state = operation.get("state")
    if (
        operation.get("provider") != "render"
        or operation.get("operation_kind") != "create_service"
        or state != "CONFIRMED"
        or operation.get("provider_identity") != expected_identity
        or operation.get("fingerprint_version") != "sha256-json-v1"
        or not isinstance(operation.get("request_fingerprint"), str)
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", operation["request_fingerprint"])
    ):
        return False
    if state == "CONFIRMED":
        result = operation.get("result")
        if (
            not isinstance(result, dict)
            or not isinstance(result.get("id"), str)
            or not result["id"].strip()
        ):
            return False
    return True


def render_recovery_identity_from_order(payload: dict) -> dict | None:
    """Return persisted Render identity only when all required fields are present."""
    if not isinstance(payload, dict):
        return None
    service_name = payload.get("render_service_name")
    root_dir = payload.get("project_repo_path")
    branch = payload.get("project_branch")
    if not all(
        isinstance(value, str) and value.strip()
        for value in (service_name, root_dir, branch)
    ):
        return None
    identity = {
        "service_name": service_name,
        "root_dir": root_dir,
        "branch": branch,
    }
    image_ref = payload.get("container_image_ref")
    image_digest = payload.get("container_image_digest")
    credential_id = payload.get("render_registry_credential_id")
    image_fields = (image_ref, image_digest, credential_id)
    if all(value in (None, "") for value in image_fields):
        # Preserve read-only recovery for older Git-backed Render operations.
        return identity
    if not all(isinstance(value, str) and value.strip() for value in image_fields):
        return None
    if (
        not re.fullmatch(r"ghcr.io/[a-z0-9-]+/grox-generated-projects@sha256:[0-9a-f]{64}", image_ref)
        or image_digest != image_ref.rsplit("@", 1)[-1]
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", credential_id)
    ):
        return None
    identity.update({
        "image_ref": image_ref,
        "image_digest": image_digest,
        "registry_credential_id": credential_id,
    })
    return identity


def render_service_matches_request(
    service: dict,
    *,
    service_name: str,
    owner_id: str,
    repo: str,
    branch: str,
    root_dir: str,
) -> bool:
    """Accept a recovered service only when every deployment identity field matches."""
    if not isinstance(service, dict):
        return False
    actual_repo = service.get("repo")
    expected_repo = f"https://github.com/{repo}"
    if isinstance(actual_repo, str):
        actual_repo = actual_repo.rstrip("/").removesuffix(".git")
    expected_repo = expected_repo.rstrip("/").removesuffix(".git")
    return (
        isinstance(service.get("id"), str)
        and bool(service.get("id").strip())
        and service.get("name") == service_name
        and service.get("ownerId") == owner_id
        and service.get("type") == "web_service"
        and actual_repo == expected_repo
        and service.get("branch") == branch
        and service.get("rootDir") == root_dir
    )


def requires_groq_api_key(files: dict[str, str]) -> bool:
    """Detect actual Python reads of GROQ_API_KEY, not README mentions or comments."""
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
        string_constants = {}

        def static_string_value(expression):
            """Resolve only literal strings, constant aliases, and literal concatenation."""
            if isinstance(expression, ast.Constant) and isinstance(expression.value, str):
                return expression.value
            if isinstance(expression, ast.Name):
                return string_constants.get(expression.id)
            if isinstance(expression, ast.BinOp) and isinstance(expression.op, ast.Add):
                left = static_string_value(expression.left)
                right = static_string_value(expression.right)
                if isinstance(left, str) and isinstance(right, str):
                    return left + right
            return None

        # Resolve simple string constants to a fixed point so declaration order
        # and aliases do not affect detection (KEY = PREFIX + "API_KEY").
        changed = True
        while changed:
            changed = False
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign):
                    targets, value = node.targets, node.value
                elif isinstance(node, ast.AnnAssign):
                    targets, value = [node.target], node.value
                else:
                    continue
                resolved = static_string_value(value)
                if resolved is None:
                    continue
                for target in targets:
                    if isinstance(target, ast.Name) and target.id not in string_constants:
                        string_constants[target.id] = resolved
                        changed = True

        def is_groq_key_expression(expression):
            return static_string_value(expression) == "GROQ_API_KEY"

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

        # Track direct, copied, and dict()-materialized environment mappings.
        # Iterate to a fixed point so AST traversal order cannot miss alias chains.
        changed = True
        while changed:
            changed = False
            for node in ast.walk(tree):
                targets = []
                value = None
                if isinstance(node, ast.Assign):
                    targets = node.targets
                    value = node.value
                elif isinstance(node, ast.AnnAssign):
                    targets = [node.target]
                    value = node.value
                if value is None:
                    continue

                mapping = value
                # Unwrap nested copies/materializations such as
                # dict(os.environ.copy()) and os.environ.copy().copy().
                while isinstance(mapping, ast.Call):
                    if (
                        isinstance(mapping.func, ast.Attribute)
                        and mapping.func.attr == "copy"
                        and not mapping.args
                        and not mapping.keywords
                    ):
                        mapping = mapping.func.value
                    elif isinstance(mapping.func, ast.Name) and mapping.func.id == "dict":
                        if mapping.args:
                            # dict(mapping, extra=...) still copies values from
                            # the first mapping argument.
                            mapping = mapping.args[0]
                        else:
                            # dict(**mapping) also reads every mapping value.
                            unpacked = next(
                                (
                                    keyword.value
                                    for keyword in mapping.keywords
                                    if keyword.arg is None
                                ),
                                None,
                            )
                            if unpacked is None:
                                break
                            mapping = unpacked
                    else:
                        break

                is_os_environ_alias = (
                    isinstance(mapping, ast.Attribute)
                    and mapping.attr == "environ"
                    and isinstance(mapping.value, ast.Name)
                    and mapping.value.id in os_aliases
                )
                is_imported_environ_alias = (
                    isinstance(mapping, ast.Name) and mapping.id in environ_aliases
                )
                is_environ_unpack = (
                    isinstance(mapping, ast.Dict)
                    and any(
                        key is None
                        and (
                            (
                                isinstance(item, ast.Attribute)
                                and item.attr == "environ"
                                and isinstance(item.value, ast.Name)
                                and item.value.id in os_aliases
                            )
                            or (
                                isinstance(item, ast.Name)
                                and item.id in environ_aliases
                            )
                        )
                        for key, item in zip(mapping.keys, mapping.values)
                    )
                )
                if is_os_environ_alias or is_imported_environ_alias or is_environ_unpack:
                    for target in targets:
                        if isinstance(target, ast.Name) and target.id not in environ_aliases:
                            environ_aliases.add(target.id)
                            changed = True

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
                is_environ_mapping = (
                    isinstance(func, ast.Attribute)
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
                # These mapping methods return the existing value, so they
                # are reads just like get() and subscription. setdefault()
                # can also return an existing secret without changing it.
                is_environ_value_read = (
                    is_environ_mapping
                    and func.attr in {"get", "pop", "setdefault", "__getitem__"}
                )
                if (is_getenv or is_environ_value_read) and node.args:
                    first = node.args[0]
                    if is_groq_key_expression(first):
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
                if is_os_environ and is_groq_key_expression(key):
                    return True
    return False


def build_render_image_service_payload(
    *,
    service_name: str,
    owner_id: str,
    repository: str,
    image_ref: str,
    registry_credential_id: str,
    extra_env: dict[str, str] | None = None,
    is_bot2_service: bool = False,
) -> dict:
    """Build a Render image-backed service request pinned to one immutable digest."""
    if not isinstance(service_name, str) or not re.fullmatch(
        r"[a-z0-9][a-z0-9-]{2,62}", service_name
    ):
        raise ValueError("Некоректна назва Render-сервісу.")
    if not isinstance(owner_id, str) or not owner_id.strip():
        raise ValueError("Render ownerId відсутній.")
    if not isinstance(repository, str) or not re.fullmatch(
        r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository
    ):
        raise ValueError("Некоректний GitHub repository.")
    if not isinstance(registry_credential_id, str) or not re.fullmatch(
        r"[A-Za-z0-9_-]{1,128}", registry_credential_id
    ):
        raise ValueError("Render GHCR credential ID відсутній або некоректний.")

    repo_owner = repository.split("/", 1)[0].lower()
    expected_prefix = f"ghcr.io/{repo_owner}/grox-generated-projects@"
    if (
        not isinstance(image_ref, str)
        or not image_ref.startswith(expected_prefix)
        or not re.fullmatch(
            re.escape(expected_prefix) + r"sha256:[0-9a-f]{64}", image_ref
        )
    ):
        raise ValueError("Render image must be the trusted GHCR image pinned by SHA-256 digest.")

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
        raise ValueError("Змінні середовища Bot 2 заборонені для звичайних Discord-ботів.")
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
        validate_bot2_storage(True, supplied.get("DATABASE_URL"))

    if "DISCORD_TOKEN" not in supplied:
        raise ValueError("Для Discord-бота потрібен окремий DISCORD_TOKEN.")
    supplied = dict(supplied)
    token = normalize_discord_token(supplied["DISCORD_TOKEN"])
    if not token:
        raise ValueError("Для Discord-бота потрібен окремий DISCORD_TOKEN.")
    supplied["DISCORD_TOKEN"] = token
    if is_bot2_service:
        supplied["DATABASE_URL"] = supplied["DATABASE_URL"].strip()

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
        "autoDeployTrigger": "off",
        "image": {
            "imagePath": image_ref,
            "ownerId": owner_id,
            "registryCredentialId": registry_credential_id,
        },
        "envVars": env_vars,
        "serviceDetails": {
            "runtime": "image",
            "plan": "free",
            "region": "frankfurt",
            "healthCheckPath": "/health" if is_bot2_service else "/",
        },
    }




def render_environment_fingerprints_from_order(
    payload: dict,
    *,
    expected_token_fingerprint: str,
) -> dict[str, str] | None:
    """Load persisted environment hashes for read-only Render reconciliation."""
    if not isinstance(payload, dict):
        return None
    fingerprints = payload.get("render_environment_fingerprints")
    if not isinstance(fingerprints, dict) or not fingerprints:
        return None
    if (
        not isinstance(expected_token_fingerprint, str)
        or not re.fullmatch(r"[0-9a-f]{64}", expected_token_fingerprint)
        or fingerprints.get("DISCORD_TOKEN") != expected_token_fingerprint
        or "PORT" in fingerprints
    ):
        return None
    if any(
        not isinstance(key, str)
        or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", key)
        or not isinstance(digest, str)
        or not re.fullmatch(r"[0-9a-f]{64}", digest)
        for key, digest in fingerprints.items()
    ):
        return None
    return {
        **fingerprints,
        "PORT": hashlib.sha256(b"10000").hexdigest(),
    }


def render_environment_matches_fingerprints(env_vars, expected_fingerprints) -> bool:
    """Compare Render's returned env-var values by SHA-256 without exposing secrets."""
    if not isinstance(env_vars, list) or not isinstance(expected_fingerprints, dict):
        return False
    if not expected_fingerprints:
        return False
    if any(
        not isinstance(key, str)
        or not key
        or not isinstance(digest, str)
        or not re.fullmatch(r"[0-9a-f]{64}", digest)
        for key, digest in expected_fingerprints.items()
    ):
        return False

    observed = {}
    for item in env_vars:
        if not isinstance(item, dict):
            return False
        variable = item.get("envVar")
        if not isinstance(variable, dict):
            return False
        key = variable.get("key")
        value = variable.get("value")
        if (
            not isinstance(key, str)
            or not key
            or not isinstance(value, str)
            or key in observed
        ):
            return False
        observed[key] = hashlib.sha256(value.encode("utf-8")).hexdigest()

    return observed == expected_fingerprints


def render_image_service_matches_request(
    service: dict,
    *,
    service_name: str,
    owner_id: str,
    image_ref: str,
    registry_credential_id: str,
    plan: str = "free",
    region: str = "frankfurt",
    health_check_path: str = "/",
    auto_deploy_trigger: str = "off",
) -> bool:
    """Accept recovery only when the exact immutable image and registry credential match."""
    if not isinstance(service, dict):
        return False
    details = service.get("serviceDetails")
    credential = service.get("registryCredential")
    if not isinstance(details, dict) or not isinstance(credential, dict):
        return False
    return (
        isinstance(service.get("id"), str)
        and bool(service["id"].strip())
        and service.get("name") == service_name
        and service.get("ownerId") == owner_id
        and service.get("type") == "web_service"
        and service.get("imagePath") == image_ref
        and credential.get("id") == registry_credential_id
        and details.get("runtime") == "image"
        and details.get("plan") == plan
        and details.get("region") == region
        and details.get("healthCheckPath") == health_check_path
        and service.get("autoDeployTrigger") == auto_deploy_trigger
    )


def select_render_ghcr_credential_id(
    credentials,
    *,
    credential_name: str = "Grox GHCR",
    expected_username: str | None = None,
) -> str:
    """Select exactly one preconfigured GitHub Container Registry credential."""
    if isinstance(credentials, dict):
        credentials = credentials.get("items", credentials.get("credentials"))
    if not isinstance(credentials, list):
        raise ValueError("Render registry credential list is malformed.")
    if not isinstance(credential_name, str) or not credential_name.strip():
        raise ValueError("Render GHCR credential name is missing.")
    if expected_username is not None and (
        not isinstance(expected_username, str) or not expected_username.strip()
    ):
        raise ValueError("Expected GitHub registry username is invalid.")

    matches = [
        item for item in credentials
        if isinstance(item, dict)
        and item.get("name") == credential_name
        and item.get("registry") == "GITHUB"
        and (
            expected_username is None
            or (
                isinstance(item.get("username"), str)
                and item["username"].casefold() == expected_username.casefold()
            )
        )
        and isinstance(item.get("id"), str)
        and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", item["id"])
    ]
    if len(matches) != 1:
        raise ValueError(
            "Render must contain exactly one matching GitHub Container Registry credential."
        )
    return matches[0]["id"]
