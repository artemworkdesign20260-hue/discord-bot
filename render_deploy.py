"""Pure helpers for constructing and validating Render service requests."""
import re
from pathlib import PurePosixPath


_ALLOWED_GENERATED_ENV = {
    "DISCORD_TOKEN",
}



class RenderServiceCreationError(RuntimeError):
    """Render creation failure with an explicit service-creation certainty flag."""

    def __init__(self, message: str, *, creation_uncertain: bool):
        super().__init__(message)
        self.creation_uncertain = bool(creation_uncertain)


def render_creation_outcome_uncertain(status: int) -> bool:
    """Treat invalid status data and ambiguous HTTP outcomes as uncertain."""
    # Invalid transport/status values must not be interpreted as a definitive
    # rejection: a malformed adapter response cannot prove that creation did
    # not happen. Reconcile exact identity before releasing token reservations.
    if type(status) is not int or not 100 <= status <= 599:
        return True
    # HTTP 409 can mean the named service already exists after an earlier
    # create succeeded but its response was lost.
    return status in {408, 409, 429} or status >= 500


def normalize_discord_token(value: str | None) -> str | None:
    """Trim accidental whitespace and treat an empty Discord token as missing."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError("Discord token must be a string.")
    normalized = value.strip()
    return normalized or None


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
    if is_bot2_service:
        raise ValueError(
            "Розгортання Bot 2 заблоковано до впровадження перевіреної ізоляції бази даних на рівні замовлення."
        )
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
            "healthCheckPath": "/",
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
    if not _valid_render_service_id(service_id):
        raise RuntimeError(
            "Render повернув відсутній або некоректний ID сервісу; "
            "результат потрібно перевірити в Dashboard."
        )

    returned_name = service.get("name")
    if returned_name is not None and returned_name != service_name:
        raise RuntimeError(
            "Render повернув сервіс з іншою назвою; результат потрібно перевірити через reconciliation."
        )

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


def render_service_page_cursor(listed, seen_cursors=()) -> str | None:
    """Validate a Render service-list page and return its final pagination cursor."""
    if not isinstance(listed, list):
        raise RuntimeError("Render service page must be a list.")
    if not listed:
        return None
    seen = set(seen_cursors)
    last_cursor = None
    page_cursors: set[str] = set()
    for item in listed:
        if not isinstance(item, dict):
            raise RuntimeError("Render service page contains a malformed entry.")
        cursor = item.get("cursor")
        if not isinstance(cursor, str) or not cursor.strip():
            raise RuntimeError("Render service page contains an invalid pagination cursor.")
        if cursor in seen or cursor in page_cursors:
            raise RuntimeError("Render service pagination repeated without progress.")
        page_cursors.add(cursor)
        last_cursor = cursor
    return last_cursor


def render_recovery_payload_updates(service_id: str, service_url: str | None) -> dict:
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
        updates["deployment_url"] = service_url.strip().rstrip("/")
    return updates


def render_owner_id_from_response(data) -> str | None:
    """Return a workspace only when the API response identifies one unambiguous owner."""
    if isinstance(data, list):
        owners = data
    elif isinstance(data, dict):
        owners = data.get("owners") or data.get("items")
    else:
        return None

    if not isinstance(owners, list) or not owners:
        return None

    owner_ids = set()
    for entry in owners:
        if not isinstance(entry, dict):
            return None
        nested_owner = entry.get("owner")
        if nested_owner is not None and not isinstance(nested_owner, dict):
            return None
        owner_id = (
            nested_owner.get("id")
            if isinstance(nested_owner, dict)
            else None
        ) or entry.get("id")
        if not isinstance(owner_id, str) or not owner_id.strip():
            return None
        owner_ids.add(owner_id.strip())

    # Never silently deploy into the first workspace when credentials expose
    # multiple workspaces. Require explicit configuration before choosing one.
    if len(owner_ids) != 1:
        return None
    return next(iter(owner_ids))


def render_recovery_identity_from_order(payload: dict) -> dict | None:
    """Return a complete persisted deployment intent suitable for exact recovery.

    The provider service ID may be absent only when the create response was
    lost. In that case every other immutable identity field is still required,
    and the provider candidate must match them all before its ID is persisted.
    """
    if not isinstance(payload, dict):
        return None
    fields = (
        "render_workspace_id",
        "render_service_name",
        "render_owner_id",
        "render_repo",
        "project_branch",
        "project_repo_path",
    )
    values = {field: payload.get(field) for field in fields}
    if any(not isinstance(value, str) or not value.strip() for value in values.values()):
        return None
    if values["render_workspace_id"].strip() != values["render_owner_id"].strip():
        return None
    service_id = payload.get("render_service_id")
    if service_id is not None and (
        not isinstance(service_id, str) or not _valid_render_service_id(service_id.strip())
    ):
        return None
    repo = values["render_repo"].strip()
    parts = repo.split("/")
    if (
        len(parts) != 2
        or any(not part or part in {".", ".."} for part in parts)
        or any(re.search(r"[\s?#%]", part) for part in parts)
    ):
        return None
    return {
        "workspace_id": values["render_workspace_id"].strip(),
        "service_id": service_id.strip() if isinstance(service_id, str) else None,
        "service_name": values["render_service_name"].strip(),
        "owner_id": values["render_owner_id"].strip(),
        "repo": repo,
        "root_dir": values["project_repo_path"].strip(),
        "branch": values["project_branch"].strip(),
    }


def render_verified_identity_from_order(payload: dict) -> dict | None:
    """Return a complete immutable Render identity persisted in an order payload.

    Recovery hints (name, branch, and root directory) are deliberately not
    upgraded into proof of identity. All provider and repository identifiers
    must have been durably recorded before this helper returns a record.
    """
    if not isinstance(payload, dict):
        return None
    fields = (
        "render_workspace_id",
        "render_service_id",
        "render_service_name",
        "render_owner_id",
        "render_repo",
        "project_branch",
        "project_repo_path",
    )
    values = {field: payload.get(field) for field in fields}
    if any(not isinstance(value, str) or not value.strip() for value in values.values()):
        return None
    if values["render_workspace_id"] != values["render_owner_id"]:
        return None
    if not _valid_render_service_id(values["render_service_id"]):
        return None
    repo = values["render_repo"].strip()
    parts = repo.split("/")
    if (
        len(parts) != 2
        or any(not part or part in {".", ".."} for part in parts)
        or any(re.search(r"[\s?#%]", part) for part in parts)
    ):
        return None
    return {
        "workspace_id": values["render_workspace_id"].strip(),
        "service_id": values["render_service_id"].strip(),
        "service_name": values["render_service_name"].strip(),
        "owner_id": values["render_owner_id"].strip(),
        "repo": repo,
        "branch": values["project_branch"].strip(),
        "root_dir": values["project_repo_path"].strip(),
    }


def _valid_render_service_id(value: object) -> bool:
    """Accept only a bounded opaque Render service identifier."""
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{2,127}", value) is not None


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
    # Missing expected identity fields must never compare equal to missing or
    # empty provider fields. In particular, an empty owner/branch/root path
    # must not turn a partial recovery record into a verified resource.
    expected_fields = (service_name, owner_id, repo, branch, root_dir)
    if any(not isinstance(value, str) or not value.strip() for value in expected_fields):
        return False
    # The caller supplies the persisted GitHub "owner/repository" path,
    # never an arbitrary URL or a path with query/fragment components. A
    # loose slash check would let malformed identities pass the 404/absence
    # path even though they could never identify the intended repository.
    repo_path = repo.strip()
    repo_parts = repo_path.split("/")
    if (
        len(repo_parts) != 2
        or any(not part or part in {".", ".."} for part in repo_parts)
        or any(re.search(r"[\s?#%]", part) for part in repo_parts)
        or repo_path.startswith("https://")
    ):
        return False
    actual_repo = service.get("repo")
    expected_repo = f"https://github.com/{repo}"
    if isinstance(actual_repo, str):
        actual_repo = actual_repo.rstrip("/").removesuffix(".git")
    expected_repo = expected_repo.rstrip("/").removesuffix(".git")
    return (
        _valid_render_service_id(service.get("id"))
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



def render_service_observation(
    status: int,
    service,
    *,
    service_id: str,
    service_name: str,
    owner_id: str,
    repo: str,
    branch: str,
    root_dir: str,
    previously_verified_identity: dict | None,
    credential_workspace_id: str,
    authenticated: bool,
) -> str:
    """Classify an authenticated Render GET without turning access failures into absence.

    ABSENT is only meaningful after the exact resource identity was
    previously persisted and verified. A boolean assertion is insufficient:
    callers must pass the complete persisted identity record. The authenticated
    credential workspace must exactly match the workspace ID in that record.
    """
    if (
        authenticated is not True
        or type(status) is not int
        or not _valid_render_service_id(service_id)
    ):
        return "UNKNOWN"
    identity_fields = {
        "workspace_id", "service_id", "service_name", "owner_id",
        "repo", "branch", "root_dir",
    }
    if (
        not isinstance(previously_verified_identity, dict)
        or set(previously_verified_identity) != identity_fields
        or any(
            not isinstance(value, str) or not value.strip()
            for value in previously_verified_identity.values()
        )
    ):
        return "UNKNOWN"
    expected_identity = {
        "workspace_id": previously_verified_identity["workspace_id"],
        "service_id": service_id,
        "service_name": service_name,
        "owner_id": owner_id,
        "repo": repo,
        "branch": branch,
        "root_dir": root_dir,
    }
    if previously_verified_identity != expected_identity:
        return "UNKNOWN"
    if (
        not isinstance(credential_workspace_id, str)
        or not credential_workspace_id.strip()
        or previously_verified_identity["workspace_id"] != credential_workspace_id
    ):
        return "UNKNOWN"
    expected_fields = (service_name, owner_id, repo, branch, root_dir)
    if any(not isinstance(value, str) or not value.strip() for value in expected_fields):
        return "UNKNOWN"
    repo_path = repo.strip()
    repo_parts = repo_path.split("/")
    if (
        len(repo_parts) != 2
        or any(not part or part in {".", ".."} for part in repo_parts)
        or any(re.search(r"[\s?#%]", part) for part in repo_parts)
        or repo_path.startswith("https://")
    ):
        return "UNKNOWN"
    if status == 404:
        # Render documents 404 as "unable to find the requested resource".
        # 410, 401, 403, 429, and server/network failures are deliberately
        # not treated as proof that the previously verified resource is gone.
        return "ABSENT"
    if status != 200 or not isinstance(service, dict):
        return "UNKNOWN"
    if service.get("id") != service_id:
        return "UNKNOWN"
    if not render_service_matches_request(
        service,
        service_name=service_name,
        owner_id=owner_id,
        repo=repo,
        branch=branch,
        root_dir=root_dir,
    ):
        return "UNKNOWN"
    return "PRESENT"


def render_delete_acknowledgement(status: int, service_id: str) -> str:
    """Classify a DELETE response as an acknowledgement, never as proof of absence.

    The caller must perform a separate authenticated GET and pass its result
    through render_service_observation before any cleanup can be considered
    independently verified.
    """
    if type(status) is not int or status != 204:
        return "UNKNOWN"
    if not _valid_render_service_id(service_id):
        return "UNKNOWN"
    return "DELETE_ACKNOWLEDGED"

async def observe_render_service_via_api(
    session,
    api_key: str,
    *,
    service_id: str,
    service_name: str,
    owner_id: str,
    repo: str,
    branch: str,
    root_dir: str,
    previously_verified_identity: dict | None,
    credential_workspace_id: str,
) -> str:
    """Verify the API key's workspace scope, then read one exact Render service.

    Both requests are read-only. The workspace ID is checked against the
    authenticated GET /owners response made with the same API key. Provider
    access, transport, parsing, and identity failures are UNKNOWN, never
    ABSENT. This helper never creates or deletes resources.
    """
    if (
        not isinstance(api_key, str)
        or not api_key
        or api_key != api_key.strip()
        or any(char.isspace() for char in api_key)
        or not _valid_render_service_id(service_id)
        or not isinstance(credential_workspace_id, str)
        or not credential_workspace_id.strip()
    ):
        return "UNKNOWN"

    headers = {
        "Authorization": "Bearer " + api_key,
        "Accept": "application/json",
    }
    try:
        async with session.get(
            "https://api.render.com/v1/owners",
            headers=headers,
        ) as owners_response:
            if type(owners_response.status) is not int or owners_response.status != 200:
                return "UNKNOWN"
            try:
                owners_payload = await owners_response.json(content_type=None)
            except Exception:
                return "UNKNOWN"

        if isinstance(owners_payload, list):
            owners = owners_payload
        elif isinstance(owners_payload, dict):
            owners = owners_payload.get("owners") or owners_payload.get("items")
        else:
            return "UNKNOWN"
        if not isinstance(owners, list) or not owners:
            return "UNKNOWN"

        authorized_owner_ids = []
        for entry in owners:
            if not isinstance(entry, dict):
                return "UNKNOWN"
            nested_owner = entry.get("owner")
            owner = nested_owner if isinstance(nested_owner, dict) else entry
            owner_id_value = owner.get("id")
            if not isinstance(owner_id_value, str) or not owner_id_value.strip():
                return "UNKNOWN"
            authorized_owner_ids.append(owner_id_value.strip())
        # A key with access to multiple owners is broader than the exact
        # persisted QA workspace scope. Do not select one owner from a
        # multi-workspace credential and accidentally treat it as isolated.
        distinct_owner_ids = set(authorized_owner_ids)
        if (
            len(distinct_owner_ids) != 1
            or credential_workspace_id not in distinct_owner_ids
        ):
            return "UNKNOWN"

        url = "https://api.render.com/v1/services/" + service_id
        async with session.get(url, headers=headers) as response:
            status = response.status
            if type(status) is not int:
                return "UNKNOWN"
            if status == 200:
                try:
                    service = await response.json(content_type=None)
                except Exception:
                    return "UNKNOWN"
            else:
                service = None
    except Exception:
        return "UNKNOWN"

    return render_service_observation(
        status,
        service,
        service_id=service_id,
        service_name=service_name,
        owner_id=owner_id,
        repo=repo,
        branch=branch,
        root_dir=root_dir,
        previously_verified_identity=previously_verified_identity,
        credential_workspace_id=credential_workspace_id,
        authenticated=True,
    )
