"""Atomic multi-file publication to a GitHub branch using the Git Database API.

All generated files are written into one tree and one commit. The branch ref is
updated only after GitHub has accepted the complete commit.
"""
from pathlib import PurePosixPath
from urllib.parse import quote, urlsplit
import re
import unicodedata

MAX_PROJECT_FILES = 500
MAX_PROJECT_PATH_BYTES = 1024
MAX_PROJECT_FILE_BYTES = 1024 * 1024
MAX_PROJECT_TOTAL_BYTES = 8 * 1024 * 1024


def build_github_tree_entries(root_dir: str, files: dict[str, str]) -> list[dict[str, str]]:
    """Validate generated paths and produce Git tree entries under root_dir."""
    if not isinstance(root_dir, str) or not root_dir.strip():
        raise ValueError("Каталог проєкту GitHub порожній.")

    root_parts = root_dir.split("/")
    root = PurePosixPath(root_dir)
    try:
        root_bytes = root_dir.encode("utf-8", errors="strict")
    except UnicodeEncodeError as error:
        raise ValueError("Кореневий каталог містить некоректний Unicode.") from error
    reserved_root_names = {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{index}" for index in range(1, 10)),
        *(f"LPT{index}" for index in range(1, 10)),
    }
    if (
        not root.parts
        or root.is_absolute()
        or "\\" in root_dir
        or ":" in root_dir
        or len(root_bytes) > MAX_PROJECT_PATH_BYTES
        or unicodedata.normalize("NFC", root_dir) != root_dir
        or any(
            part in {"", ".", ".."}
            or part.endswith((".", " "))
            or part.split(".", 1)[0].upper() in reserved_root_names
            or any(
                unicodedata.category(character) in {"Cc", "Cf"}
                for character in part
            )
            for part in root_parts
        )
    ):
        raise ValueError("Некоректний кореневий каталог проєкту.")

    if not isinstance(files, dict) or not files:
        raise ValueError("Немає файлів для публікації в GitHub.")
    file_items = list(files.items())
    if len(file_items) > MAX_PROJECT_FILES:
        raise ValueError("Проєкт містить забагато файлів.")
    if any(not isinstance(filename, str) for filename, _ in file_items):
        raise ValueError("Назва файлу проєкту порожня або некоректна.")

    entries = []
    seen = set()
    canonical_seen = set()
    total_bytes = 0
    for filename, content in sorted(file_items, key=lambda item: item[0]):
        if not isinstance(filename, str) or not filename.strip():
            raise ValueError("Назва файлу проєкту порожня або некоректна.")
        try:
            filename_bytes = filename.encode("utf-8", errors="strict")
        except UnicodeEncodeError as error:
            raise ValueError("Назва файлу проєкту містить некоректний Unicode.") from error
        raw_parts = filename.split("/")
        relative = PurePosixPath(filename)
        reserved_windows_names = {
            "CON", "PRN", "AUX", "NUL",
            *(f"COM{index}" for index in range(1, 10)),
            *(f"LPT{index}" for index in range(1, 10)),
        }
        if (
            not relative.parts
            or relative.is_absolute()
            or "\\" in filename
            or ":" in filename
            or unicodedata.normalize("NFC", filename) != filename
            or any(
                part in {"", ".", ".."}
                or part.endswith((".", " "))
                or part.split(".", 1)[0].upper() in reserved_windows_names
                for part in raw_parts
            )
            or any(
                unicodedata.category(character) in {"Cc", "Cf"}
                for character in filename
            )
            or len(filename_bytes) > MAX_PROJECT_PATH_BYTES
        ):
            raise ValueError(f"Некоректний шлях файлу проєкту: {filename!r}.")
        full_path = str(root / relative)
        if len(full_path.encode("utf-8")) > MAX_PROJECT_PATH_BYTES:
            raise ValueError(f"Шлях файлу проєкту надто довгий: {full_path!r}.")
        canonical_path = full_path.casefold()
        if full_path in seen or canonical_path in canonical_seen:
            raise ValueError(f"Повторний або неоднозначний шлях файлу проєкту: {full_path}.")
        for index in range(1, len(full_path.split("/"))):
            parent_path = "/".join(full_path.split("/")[:index]).casefold()
            if parent_path in canonical_seen:
                raise ValueError(
                    f"Конфлікт файлу й каталогу в наборі проєкту: {parent_path} та {full_path}."
                )
        if any(existing.startswith(canonical_path + "/") for existing in canonical_seen):
            raise ValueError(
                f"Конфлікт файлу й каталогу в наборі проєкту: {full_path}."
            )
        if not isinstance(content, str):
            raise ValueError(f"Вміст файлу {filename!r} має бути текстом.")
        if len(content) > MAX_PROJECT_FILE_BYTES:
            raise ValueError(f"Файл {filename!r} перевищує допустимий розмір.")
        try:
            content_bytes = content.encode("utf-8", errors="strict")
        except UnicodeEncodeError as error:
            raise ValueError(f"Файл {filename!r} містить некоректний Unicode.") from error
        if len(content_bytes) > MAX_PROJECT_FILE_BYTES:
            raise ValueError(f"Файл {filename!r} перевищує допустимий розмір.")
        total_bytes += len(full_path.encode("utf-8")) + len(content_bytes)
        if total_bytes > MAX_PROJECT_TOTAL_BYTES:
            raise ValueError("Загальний розмір проєкту перевищує допустиму межу.")
        seen.add(full_path)
        canonical_seen.add(canonical_path)
        entries.append({
            "path": full_path,
            "mode": "100644",
            "type": "blob",
            "content": content,
        })

    # Git trees cannot contain a blob at a path that is also a directory
    # containing another generated file (for example, config.py and
    # config.py/settings.json). Reject this before making any GitHub API calls.
    paths = set(seen)
    for path in paths:
        for parent in PurePosixPath(path).parents:
            if str(parent) in paths:
                raise ValueError(
                    f"Конфлікт файлу й каталогу в наборі проєкту: {parent!s} та {path!s}."
                )

    return entries



def validate_git_branch_name(branch: str) -> str:
    """Reject malformed Git refs before they are interpolated into API paths."""
    if not isinstance(branch, str) or not branch or branch.strip() != branch:
        raise ValueError("Некоректна гілка GitHub.")
    parts = branch.split("/")
    if (
        branch.startswith("/")
        or branch.endswith("/")
        or "//" in branch
        or any(
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", part)
            or ".." in part
            or part.endswith(".")
            or part.endswith(".lock")
            for part in parts
        )
    ):
        raise ValueError("Некоректна гілка GitHub.")
    return branch


def generated_project_branch(root_dir: str, prefix: str = "generated-projects") -> str:
    """Return a safe, isolated Git branch for one generated project directory."""
    if not isinstance(root_dir, str) or not root_dir.strip():
        raise ValueError("Каталог проєкту GitHub порожній.")
    root_parts = root_dir.split("/")
    root = PurePosixPath(root_dir)
    if (
        not root.parts
        or root.is_absolute()
        or "\\" in root_dir
        or ":" in root_dir
        or unicodedata.normalize("NFC", root_dir) != root_dir
        or any(
            part in {"", ".", ".."}
            or part.endswith((".", " "))
            or part.split(".", 1)[0].upper() in {
                "CON", "PRN", "AUX", "NUL",
                *(f"COM{index}" for index in range(1, 10)),
                *(f"LPT{index}" for index in range(1, 10)),
            }
            or any(ord(character) < 32 or ord(character) == 127 for character in part)
            for part in root_parts
        )
    ):
        raise ValueError("Некоректний кореневий каталог проєкту.")

    if not isinstance(prefix, str) or not prefix.strip():
        raise ValueError("Префікс гілки згенерованих проєктів порожній.")
    prefix = prefix.strip().strip("/")
    prefix_parts = prefix.split("/")
    if any(
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", part)
        or part.endswith(".lock")
        for part in prefix_parts
    ):
        raise ValueError("Некоректний префікс гілки згенерованих проєктів.")

    project_slug = root.parts[-1]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", project_slug):
        raise ValueError("Некоректна назва каталогу згенерованого проєкту.")
    return f"{prefix}/{project_slug}"


async def publish_files_atomically(
    session,
    api_url: str,
    headers: dict[str, str],
    repo: str,
    branch: str,
    root_dir: str,
    files: dict[str, str],
    commit_message: str,
    *,
    create_branch_if_missing: bool = False,
    base_branch: str | None = None,
    orphan_new_branch: bool = False,
) -> dict:
    """Publish a complete project; optionally create a parentless, clean project branch."""
    if orphan_new_branch and not create_branch_if_missing:
        raise ValueError("Ізольована публікація потребує create_branch_if_missing=True.")
    if not isinstance(commit_message, str) or not commit_message.strip() or len(commit_message) > 500:
        raise ValueError("Некоректне або надто довге повідомлення коміту.")
    if any(unicodedata.category(character) in {"Cc", "Cf"} for character in commit_message):
        raise ValueError("Повідомлення коміту містить керівні символи.")
    if (
        not isinstance(repo, str)
        or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
        or any(part in {".", ".."} for part in repo.split("/"))
    ):
        raise ValueError("Некоректний шлях репозиторію GitHub.")
    if not isinstance(api_url, str) or not api_url.strip():
        raise ValueError("GitHub API URL порожній або некоректний.")
    try:
        api_parts = urlsplit(api_url)
        api_host = api_parts.hostname
        _ = api_parts.port
    except ValueError as error:
        raise ValueError("GitHub API URL некоректний.") from error
    if (
        api_parts.scheme != "https"
        or not api_host
        or api_parts.username is not None
        or api_parts.password is not None
        or api_parts.query
        or api_parts.fragment
        or any(unicodedata.category(character) in {"Cc", "Cf"} for character in api_url)
        or any(part in {".", ".."} for part in api_parts.path.split("/"))
    ):
        raise ValueError("GitHub API URL має використовувати безпечну HTTPS адресу.")

    api_url = api_url.rstrip("/")
    if not isinstance(headers, dict):
        raise ValueError("Заголовки GitHub API мають бути словником.")
    header_items = list(headers.items())
    safe_headers = {}
    seen_header_names = set()
    header_bytes = 0
    for name, value in header_items:
        if (
            not isinstance(name, str)
            or not name.isascii()
            or not re.fullmatch(r"[A-Za-z0-9-]+", name)
            or not isinstance(value, str)
            or not value.isascii()
            or len(value) > 8192
            or any(ord(character) < 0x20 or ord(character) == 0x7f for character in value)
            or name.casefold() in seen_header_names
        ):
            raise ValueError("Заголовки GitHub API містять некоректні або неоднозначні значення.")
        seen_header_names.add(name.casefold())
        header_bytes += len(name) + len(value)
        if header_bytes > 16384:
            raise ValueError("Заголовки GitHub API перевищують допустимий розмір.")
        safe_headers[name] = value
    headers = safe_headers
    entries = build_github_tree_entries(root_dir, files)
    branch = validate_git_branch_name(branch)
    branch_ref = quote(branch, safe="/")
    base_url = f"{api_url}/repos/{repo}/git"

    async def request_json(method: str, url: str, *, payload=None):
        request = getattr(session, method.lower())
        kwargs = {"headers": headers, "allow_redirects": False}
        if payload is not None:
            kwargs["json"] = payload
        async with request(url, **kwargs) as response:
            body = await response.text()
            if response.status not in (200, 201):
                request_id = response.headers.get("X-GitHub-Request-Id", "")
                safe_id = request_id if request_id and len(request_id) <= 100 else "unavailable"
                raise RuntimeError(
                    f"GitHub atomic publish failed at {method} ({response.status}); "
                    f"request ID: {safe_id}. Жоден неповний набір файлів не був "
                    "опублікований у гілці."
                )
            try:
                import json
                return json.loads(body)
            except (ValueError, TypeError) as error:
                raise RuntimeError(
                    f"GitHub повернув некоректну JSON-відповідь на {method}; "
                    "стан публікації потрібно перевірити в репозиторії."
                ) from error

    branch_exists = True
    try:
        ref_data = await request_json(
            "GET", f"{base_url}/ref/heads/{branch_ref}"
        )
    except RuntimeError as error:
        if not create_branch_if_missing or "(404)" not in str(error):
            raise
        branch_exists = False
        ref_data = None

    if branch_exists and orphan_new_branch:
        raise RuntimeError(
            "Ізольована гілка проєкту вже існує; повторну публікацію заблоковано "
            "для захисту її дерева файлів."
        )

    base_sha = None
    base_tree_sha = None
    if branch_exists:
        base_sha = (ref_data.get("object") or {}).get("sha")
        if not isinstance(base_sha, str) or not base_sha:
            raise RuntimeError("GitHub не повернув SHA поточного коміту гілки.")
        commit_data = await request_json(
            "GET", f"{base_url}/commits/{base_sha}"
        )
        base_tree_sha = (commit_data.get("tree") or {}).get("sha")
        if not isinstance(base_tree_sha, str) or not base_tree_sha:
            raise RuntimeError("GitHub не повернув базове дерево гілки.")
    elif not orphan_new_branch:
        if not isinstance(base_branch, str) or not base_branch.strip():
            raise ValueError("Для нової гілки GitHub потрібно вказати base_branch.")
        base_branch = validate_git_branch_name(base_branch)
        ref_data = await request_json(
            "GET",
            f"{base_url}/ref/heads/{quote(base_branch, safe='/')}",
        )
        base_sha = (ref_data.get("object") or {}).get("sha")
        if not isinstance(base_sha, str) or not base_sha:
            raise RuntimeError("GitHub не повернув SHA базового коміту гілки.")
        commit_data = await request_json(
            "GET", f"{base_url}/commits/{base_sha}"
        )
        base_tree_sha = (commit_data.get("tree") or {}).get("sha")
        if not isinstance(base_tree_sha, str) or not base_tree_sha:
            raise RuntimeError("GitHub не повернув базове дерево гілки.")

    tree_payload = {"tree": entries}
    if base_tree_sha:
        tree_payload["base_tree"] = base_tree_sha
    tree_data = await request_json(
        "POST",
        f"{base_url}/trees",
        payload=tree_payload,
    )
    tree_sha = tree_data.get("sha")
    if not isinstance(tree_sha, str) or not tree_sha:
        raise RuntimeError("GitHub не повернув SHA нового дерева файлів.")

    commit_payload = {
        "message": commit_message,
        "tree": tree_sha,
    }
    if base_sha:
        commit_payload["parents"] = [base_sha]
    new_commit = await request_json(
        "POST",
        f"{base_url}/commits",
        payload=commit_payload,
    )
    new_commit_sha = new_commit.get("sha")
    if not isinstance(new_commit_sha, str) or not new_commit_sha:
        raise RuntimeError("GitHub не повернув SHA нового коміту.")

    # Publish only after the complete commit exists. Existing branches use a
    # non-forced compare-and-swap update; new project branches are created at
    # the finished commit, so no empty/partial branch becomes visible.
    ref_write_method = "PATCH" if branch_exists else "POST"
    ref_write_url = (
        f"{base_url}/refs/heads/{branch_ref}"
        if branch_exists else f"{base_url}/refs"
    )
    ref_write_payload = (
        {"sha": new_commit_sha, "force": False}
        if branch_exists
        else {"ref": f"refs/heads/{branch}", "sha": new_commit_sha}
    )
    try:
        await request_json(
            ref_write_method,
            ref_write_url,
            payload=ref_write_payload,
        )
    except Exception as write_error:
        # A timeout or 5xx can happen after GitHub has already moved/created
        # the ref. Read it back before reporting failure, so callers do not
        # mistake a successful publication for a failed one and retry blindly.
        try:
            current_ref = await request_json(
                "GET", f"{base_url}/ref/heads/{branch_ref}"
            )
        except Exception as verify_error:
            raise RuntimeError(
                "GitHub ref update outcome is uncertain; the branch must be "
                "checked before retrying. No Render service was created."
            ) from verify_error
        current_sha = (current_ref.get("object") or {}).get("sha")
        if current_sha != new_commit_sha:
            raise RuntimeError(
                "GitHub did not confirm the expected project commit at the "
                "target branch; publication outcome requires inspection. "
                "No Render service was created."
            ) from write_error


    return {
        "commit": new_commit_sha,
        "tree": tree_sha,
        "files": len(entries),
        "branch": branch,
        "branch_created": not branch_exists,
    }
