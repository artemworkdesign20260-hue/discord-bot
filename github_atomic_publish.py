"""Atomic multi-file publication to a GitHub branch using the Git Database API.

All generated files are written into one tree and one commit. The branch ref is
updated only after GitHub has accepted the complete commit.
"""
from pathlib import PurePosixPath
from urllib.parse import quote
import re
import unicodedata


MAX_GITHUB_TREE_FILE_COUNT = 64
MAX_GITHUB_TREE_FILE_BYTES = 2 * 1024 * 1024
MAX_GITHUB_TREE_TOTAL_BYTES = 5 * 1024 * 1024

_SENSITIVE_GENERATED_BASENAMES = {
    ".env",
    ".env.local",
    ".env.production",
    ".env.development",
    ".env.staging",
    "credentials.json",
    "secrets.json",
    "service-account.json",
    "id_rsa",
    "id_ed25519",
}

# Defense in depth: publication must reject recognizable credential values
# even when callers bypass the higher-level generated-project validator.
_SECRET_CONTENT_PATTERNS = (
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}", re.IGNORECASE),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}", re.IGNORECASE),
    re.compile(r"gsk_[A-Za-z0-9]{20,}", re.IGNORECASE),
    re.compile(r"sk-(?:proj|ant)-[A-Za-z0-9_-]{20,}", re.IGNORECASE),
    re.compile(r"sk-[A-Za-z0-9]{20,}", re.IGNORECASE),
    re.compile(r"sk-proj-[A-Za-z0-9_-]{20,}", re.IGNORECASE),
    re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}", re.IGNORECASE),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}", re.IGNORECASE),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"AIza[0-9A-Za-z_-]{35}"),
    re.compile(r"hf_[A-Za-z0-9]{20,}"),
    re.compile(
        r"(?<![A-Za-z0-9])[A-Za-z0-9_-]{24,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{20,}(?![A-Za-z0-9])"
    ),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)


def _contains_credential_literal(content: str) -> bool:
    return any(pattern.search(content) for pattern in _SECRET_CONTENT_PATTERNS)


class GitHubPublicationOutcomeUncertain(RuntimeError):
    """The branch ref may have been published; retain its token reservation."""

    def __init__(self, message: str, *, expected_commit_sha: str | None = None,
                 branch: str | None = None):
        super().__init__(message)
        self.expected_commit_sha = expected_commit_sha
        self.branch = branch


def build_github_tree_entries(root_dir: str, files: dict[str, str]) -> list[dict[str, str]]:
    """Validate generated paths, secrets filenames, and size limits before GitHub writes."""
    if not isinstance(root_dir, str) or not root_dir.strip():
        raise ValueError("Каталог проєкту GitHub порожній.")

    root_parts = root_dir.split("/")
    root = PurePosixPath(root_dir)
    if (
        not root.parts
        or root.is_absolute()
        or any(part in {"", ".", ".."} for part in root_parts)
        or "\\" in root_dir
        or any(unicodedata.category(char) in {"Cc", "Cs"} for char in root_dir)
    ):
        raise ValueError("Некоректний кореневий каталог проєкту.")

    if not isinstance(files, dict) or not files:
        raise ValueError("Немає файлів для публікації в GitHub.")
    if len(files) > MAX_GITHUB_TREE_FILE_COUNT:
        raise ValueError("Проєкт містить забагато файлів для безпечної публікації.")

    entries = []
    seen = set()
    normalized_seen = set()
    total_bytes = 0
    for filename, content in sorted(files.items()):
        if not isinstance(filename, str) or not filename.strip():
            raise ValueError("Назва файлу проєкту порожня або некоректна.")
        raw_parts = filename.split("/")
        relative = PurePosixPath(filename)
        if (
            not relative.parts
            or relative.is_absolute()
            or "\\" in filename
            or any(part in {"", ".", ".."} for part in raw_parts)
            or any(unicodedata.category(char) in {"Cc", "Cs"} for char in filename)
        ):
            raise ValueError(f"Некоректний шлях файлу проєкту: {filename!r}.")
        if not isinstance(content, str):
            raise ValueError(f"Вміст файлу {filename!r} має бути текстом.")
        if _contains_credential_literal(content):
            raise ValueError(
                f"Публікацію заблоковано: у файлі {filename!r} знайдено рядок, "
                "схожий на секрет або приватний ключ."
            )

        basename = relative.name.casefold()
        if (
            basename in _SENSITIVE_GENERATED_BASENAMES
            or (basename.startswith(".env.") and basename != ".env.example")
            or basename.endswith((".pem", ".key", ".p12", ".pfx"))
        ):
            raise ValueError(
                f"Публікацію заблоковано: файл {filename!r} може містити секрети."
            )

        full_path = str(root / relative)
        normalized_path = unicodedata.normalize("NFC", full_path).casefold()
        if full_path in seen or normalized_path in normalized_seen:
            raise ValueError(
                f"Повторний або неоднозначний шлях файлу проєкту: {full_path}."
            )

        file_bytes = len(content.encode("utf-8"))
        if file_bytes > MAX_GITHUB_TREE_FILE_BYTES:
            raise ValueError(f"Файл {filename!r} перевищує дозволений розмір.")
        total_bytes += file_bytes
        if total_bytes > MAX_GITHUB_TREE_TOTAL_BYTES:
            raise ValueError("Загальний розмір проєкту перевищує ліміт публікації.")

        seen.add(full_path)
        normalized_seen.add(normalized_path)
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
        or any(part in {"", ".", ".."} for part in root_parts)
        or "\\" in root_dir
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
) -> dict:
    """Create one tree and one commit, then atomically advance/create its branch ref."""
    entries = build_github_tree_entries(root_dir, files)
    branch = validate_git_branch_name(branch)
    branch_ref = quote(branch, safe="/")
    base_url = f"{api_url}/repos/{repo}/git"

    async def request_json(method: str, url: str, *, payload=None):
        request = getattr(session, method.lower())
        kwargs = {"headers": headers}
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
        if not isinstance(base_branch, str) or not base_branch.strip():
            raise ValueError("Для нової гілки GitHub потрібно вказати base_branch.") from error
        base_branch = validate_git_branch_name(base_branch)
        branch_exists = False
        ref_data = await request_json(
            "GET",
            f"{base_url}/ref/heads/{quote(base_branch, safe='/')}",
        )

    base_sha = (ref_data.get("object") or {}).get("sha")
    if not isinstance(base_sha, str) or not base_sha:
        raise RuntimeError("GitHub не повернув SHA поточного коміту гілки.")

    commit_data = await request_json(
        "GET", f"{base_url}/commits/{base_sha}"
    )
    base_tree_sha = (commit_data.get("tree") or {}).get("sha")
    if not isinstance(base_tree_sha, str) or not base_tree_sha:
        raise RuntimeError("GitHub не повернув базове дерево гілки.")

    tree_data = await request_json(
        "POST",
        f"{base_url}/trees",
        payload={"base_tree": base_tree_sha, "tree": entries},
    )
    tree_sha = tree_data.get("sha")
    if not isinstance(tree_sha, str) or not tree_sha:
        raise RuntimeError("GitHub не повернув SHA нового дерева файлів.")

    new_commit = await request_json(
        "POST",
        f"{base_url}/commits",
        payload={
            "message": commit_message,
            "tree": tree_sha,
            "parents": [base_sha],
        },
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
            raise GitHubPublicationOutcomeUncertain(
                "GitHub ref update outcome is uncertain; the branch must be "
                "checked before retrying. No Render service was created.",
                expected_commit_sha=new_commit_sha,
                branch=branch,
            ) from verify_error
        current_sha = (current_ref.get("object") or {}).get("sha")
        if current_sha != new_commit_sha:
            raise GitHubPublicationOutcomeUncertain(
                "GitHub did not confirm the expected project commit at the "
                "target branch; publication outcome requires inspection. "
                "No Render service was created.",
                expected_commit_sha=new_commit_sha,
                branch=branch,
            ) from write_error


    return {
        "commit": new_commit_sha,
        "tree": tree_sha,
        "files": len(entries),
        "branch": branch,
        "branch_created": not branch_exists,
    }


async def verify_branch_commit_read_only(
    session,
    api_url: str,
    headers: dict[str, str],
    repo: str,
    branch: str,
    expected_commit_sha: str,
) -> bool:
    """Verify repository and contents access before interpreting a missing ref (GET only).

    GitHub can return 404 for both a missing ref and insufficient access to a
    private repository's contents. Confirm repository visibility and read access
    to its default branch first; only then is a target-ref 404 a non-match.
    """
    import json

    branch = validate_git_branch_name(branch)
    if not isinstance(repo, str) or not re.fullmatch(
        r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo
    ):
        raise ValueError("Некоректний GitHub repository.")
    if not isinstance(expected_commit_sha, str) or not re.fullmatch(
        r"[a-f0-9]{40}", expected_commit_sha
    ):
        raise ValueError("Некоректний очікуваний SHA коміту GitHub.")

    repository_url = f"{api_url.rstrip('/')}/repos/{repo}"
    async with session.get(repository_url, headers=headers) as response:
        if response.status != 200:
            raise RuntimeError(
                "GitHub repository access could not be confirmed "
                f"(HTTP {response.status}); ref state remains unknown."
            )
        try:
            repository_payload = json.loads(await response.text())
        except (ValueError, TypeError) as error:
            raise RuntimeError(
                "GitHub repository access check returned invalid JSON."
            ) from error
    if not isinstance(repository_payload, dict):
        raise RuntimeError("GitHub repository access check returned an invalid object.")

    default_branch = repository_payload.get("default_branch")
    if not isinstance(default_branch, str) or not default_branch.strip():
        raise RuntimeError(
            "GitHub repository has no readable default branch; ref state remains unknown."
        )
    try:
        default_branch = validate_git_branch_name(default_branch)
    except ValueError as error:
        raise RuntimeError("GitHub repository returned an invalid default branch.") from error

    def ref_url_for(ref_branch: str) -> str:
        return (
            f"{api_url.rstrip('/')}/repos/{repo}/git/ref/heads/"
            f"{quote(ref_branch, safe='/')}"
        )

    async with session.get(ref_url_for(default_branch), headers=headers) as response:
        if response.status != 200:
            raise RuntimeError(
                "GitHub contents read access could not be confirmed "
                f"(HTTP {response.status}); target ref state remains unknown."
            )
        try:
            default_ref_payload = json.loads(await response.text())
        except (ValueError, TypeError) as error:
            raise RuntimeError(
                "GitHub default-branch access check returned invalid JSON."
            ) from error
    if (
        not isinstance(default_ref_payload, dict)
        or not isinstance(default_ref_payload.get("object"), dict)
        or not isinstance(default_ref_payload["object"].get("sha"), str)
        or not re.fullmatch(r"[a-f0-9]{40}", default_ref_payload["object"]["sha"])
    ):
        raise RuntimeError("GitHub default-branch access check returned an invalid ref.")

    async with session.get(ref_url_for(branch), headers=headers) as response:
        if response.status == 404:
            return False
        if response.status != 200:
            raise RuntimeError(
                f"GitHub read-only ref verification failed (HTTP {response.status})."
            )
        try:
            payload = json.loads(await response.text())
        except (ValueError, TypeError) as error:
            raise RuntimeError(
                "GitHub read-only ref verification returned invalid JSON."
            ) from error

    if not isinstance(payload, dict):
        raise RuntimeError("GitHub read-only ref verification returned an invalid object.")
    obj = payload.get("object")
    if not isinstance(obj, dict):
        raise RuntimeError("GitHub read-only ref verification omitted the ref object.")
    actual_sha = obj.get("sha")
    if not isinstance(actual_sha, str) or not re.fullmatch(r"[a-f0-9]{40}", actual_sha):
        raise RuntimeError("GitHub read-only ref verification omitted a valid commit SHA.")
    return actual_sha == expected_commit_sha
