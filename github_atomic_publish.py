"""Atomic multi-file publication to a GitHub branch using the Git Database API.

All generated files are written into one tree and one commit. The branch ref is
updated only after GitHub has accepted the complete commit.
"""
from pathlib import PurePosixPath
import base64
import hashlib
from urllib.parse import quote
import re


def build_github_tree_entries(root_dir: str, files: dict[str, str]) -> list[dict[str, str]]:
    """Validate generated paths and produce Git tree entries under root_dir."""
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

    if not isinstance(files, dict) or not files:
        raise ValueError("Немає файлів для публікації в GitHub.")

    entries = []
    seen = set()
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
        ):
            raise ValueError(f"Некоректний шлях файлу проєкту: {filename!r}.")
        full_path = str(root / relative)
        if full_path in seen:
            raise ValueError(f"Повторний шлях файлу проєкту: {full_path}.")
        if not isinstance(content, str):
            raise ValueError(f"Вміст файлу {filename!r} має бути текстом.")
        seen.add(full_path)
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
    expected_base_commit_sha: str | None = None,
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
    if expected_base_commit_sha is not None:
        if (
            not isinstance(expected_base_commit_sha, str)
            or not re.fullmatch(r"[0-9a-f]{40}", expected_base_commit_sha)
        ):
            raise ValueError("expected_base_commit_sha must be a lowercase 40-character SHA.")
        if not branch_exists or base_sha != expected_base_commit_sha:
            raise RuntimeError(
                "GitHub repair branch moved from its verified source commit; "
                "no repair commit was published."
            )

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
    else:
        # A successful PATCH/POST response is not enough: another writer may
        # have advanced the branch between our initial read and this write.
        # Require the exact commit to be the current branch head before the
        # caller is allowed to proceed to sandbox/Render.
        try:
            current_ref = await request_json(
                "GET", f"{base_url}/ref/heads/{branch_ref}"
            )
        except Exception as verify_error:
            raise RuntimeError(
                "GitHub accepted the ref update but its exact branch head "
                "could not be verified. No Render service was created."
            ) from verify_error
        current_sha = (current_ref.get("object") or {}).get("sha")
        if current_sha != new_commit_sha:
            raise RuntimeError(
                "GitHub branch head moved after publication; the exact "
                "published commit is not the current branch head. "
                "No Render service was created."
            )


    return {
        "commit": new_commit_sha,
        "tree": tree_sha,
        "files": len(entries),
        "branch": branch,
        "branch_created": not branch_exists,
    }




def git_blob_sha(content: str) -> str:
    if not isinstance(content, str):
        raise TypeError("Git blob content must be text")
    raw = content.encode("utf-8")
    return hashlib.sha1(
        b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw
    ).hexdigest()


def build_github_file_manifest(root_dir: str, files: dict[str, str]) -> dict[str, str]:
    entries = build_github_tree_entries(root_dir, files)
    return {
        entry["path"]: git_blob_sha(entry["content"])
        for entry in entries
    }


async def fetch_published_project_files(
    session,
    api_url: str,
    headers: dict[str, str],
    repo: str,
    branch: str,
    root_dir: str,
    expected_blob_shas: dict[str, str],
    commit_message: str,
    expected_commit_sha: str | None = None,
) -> dict | None:
    """Fetch exact published files only after manifest/tree identity is proven."""
    branch = validate_git_branch_name(branch)
    if not isinstance(expected_blob_shas, dict) or not expected_blob_shas:
        raise ValueError("expected_blob_shas must be a non-empty mapping")
    prefix = root_dir.rstrip("/") + "/"
    if any(
        not isinstance(path, str)
        or not path.startswith(prefix)
        or not isinstance(sha, str)
        or not re.fullmatch(r"[0-9a-f]{40}", sha)
        for path, sha in expected_blob_shas.items()
    ):
        raise ValueError("expected blob manifest is invalid")
    base_url = f"{api_url}/repos/{repo}/git"

    async def get_json(url: str, *, missing_is_none: bool = False):
        async with session.get(url, headers=headers) as response:
            body = await response.text()
            if missing_is_none and response.status == 404:
                return None
            if response.status != 200:
                raise RuntimeError(
                    f"GitHub project recovery GET failed HTTP {response.status}."
                )
            import json
            try:
                return json.loads(body)
            except (ValueError, TypeError) as error:
                raise RuntimeError("GitHub project recovery returned invalid JSON.") from error

    ref_data = await get_json(
        f"{base_url}/ref/heads/{quote(branch, safe='/')}",
        missing_is_none=True,
    )
    if ref_data is None:
        return None
    commit_sha = (ref_data.get("object") or {}).get("sha")
    if not isinstance(commit_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
        raise RuntimeError("GitHub project recovery ref has no valid commit SHA.")
    if expected_commit_sha is not None and commit_sha != expected_commit_sha:
        return None

    commit_data = await get_json(f"{base_url}/commits/{commit_sha}")
    if commit_data is None or commit_data.get("message") != commit_message:
        return None
    tree_sha = (commit_data.get("tree") or {}).get("sha")
    if not isinstance(tree_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", tree_sha):
        raise RuntimeError("GitHub project recovery commit has no valid tree SHA.")

    tree_data = await get_json(f"{base_url}/trees/{tree_sha}?recursive=1")
    if tree_data.get("truncated") is True:
        raise RuntimeError("GitHub project recovery tree was truncated.")
    actual = {
        entry.get("path"): entry.get("sha")
        for entry in tree_data.get("tree", [])
        if (
            isinstance(entry.get("path"), str)
            and entry["path"].startswith(prefix)
            and entry.get("type") == "blob"
        )
    }
    if actual != expected_blob_shas:
        return None

    recovered_files = {}
    for full_path, expected_sha in sorted(expected_blob_shas.items()):
        blob_data = await get_json(f"{base_url}/blobs/{expected_sha}")
        if blob_data.get("encoding") != "base64" or not isinstance(blob_data.get("content"), str):
            raise RuntimeError("GitHub project recovery blob is not base64 encoded.")
        try:
            encoded_content = "".join(blob_data["content"].split())
            raw = base64.b64decode(encoded_content, validate=True)
            content = raw.decode("utf-8")
        except (ValueError, UnicodeDecodeError) as error:
            raise RuntimeError("GitHub project recovery blob content is invalid.") from error
        if git_blob_sha(content) != expected_sha:
            raise RuntimeError("GitHub project recovery blob SHA did not match its manifest.")
        recovered_files[full_path[len(prefix):]] = content

    return {
        "files": recovered_files,
        "commit": commit_sha,
        "tree": tree_sha,
        "branch": branch,
    }



async def fetch_published_project_files_at_commit(
    session,
    api_url: str,
    headers: dict[str, str],
    repo: str,
    root_dir: str,
    expected_blob_shas: dict[str, str],
    commit_sha: str,
    commit_message: str,
) -> dict | None:
    """Recover a published project from an immutable commit, not a moving branch.

    This is required after a repair commit advances the branch: the original
    publish operation must still be recoverable from its own immutable SHA.
    Every leaf under the project root must be an expected regular blob with
    mode 100644, and each downloaded blob is re-hashed before being returned.
    """
    if not isinstance(repo, str) or not re.fullmatch(
        r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/"
        r"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,98}[A-Za-z0-9])?",
        repo,
    ):
        raise ValueError("repository must be owner/name")
    if not isinstance(commit_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
        raise ValueError("commit_sha must be a lowercase 40-character SHA")
    if not isinstance(commit_message, str) or not commit_message.strip():
        raise ValueError("commit_message is required")
    if not isinstance(root_dir, str) or not root_dir.strip():
        raise ValueError("root_dir is required")
    prefix = root_dir.rstrip("/") + "/"
    if (
        root_dir.startswith("/")
        or "\\" in root_dir
        or any(part in {"", ".", ".."} for part in root_dir.split("/"))
    ):
        raise ValueError("root_dir is invalid")
    if (
        not isinstance(expected_blob_shas, dict)
        or not expected_blob_shas
        or any(
            not isinstance(path, str)
            or not path.startswith(prefix)
            or path[len(prefix):].startswith("/")
            or "\\" in path[len(prefix):]
            or any(part in {"", ".", ".."} for part in path[len(prefix):].split("/"))
            or not isinstance(sha, str)
            or not re.fullmatch(r"[0-9a-f]{40}", sha)
            for path, sha in expected_blob_shas.items()
        )
    ):
        raise ValueError("expected blob manifest is invalid")

    base_url = f"{api_url.rstrip('/')}/repos/{repo}/git"

    async def get_json(url: str):
        async with session.get(url, headers=headers) as response:
            body = await response.text()
            if response.status == 404:
                return None
            if response.status != 200:
                raise RuntimeError(
                    f"GitHub immutable project recovery GET failed HTTP {response.status}."
                )
            try:
                import json
                return json.loads(body)
            except (ValueError, TypeError) as error:
                raise RuntimeError(
                    "GitHub immutable project recovery returned invalid JSON."
                ) from error

    commit_data = await get_json(f"{base_url}/commits/{commit_sha}")
    if (
        not isinstance(commit_data, dict)
        or commit_data.get("sha") != commit_sha
        or commit_data.get("message") != commit_message
    ):
        return None
    tree_sha = (commit_data.get("tree") or {}).get("sha")
    if not isinstance(tree_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", tree_sha):
        raise RuntimeError("GitHub immutable project recovery commit has no valid tree SHA.")
    tree_data = await get_json(f"{base_url}/trees/{tree_sha}?recursive=1")
    if tree_data is None:
        return None
    if (
        not isinstance(tree_data, dict)
        or tree_data.get("truncated") is not False
        or not isinstance(tree_data.get("tree"), list)
    ):
        raise RuntimeError("GitHub immutable project recovery tree is incomplete.")

    actual = {}
    for entry in tree_data["tree"]:
        if not isinstance(entry, dict):
            raise RuntimeError("GitHub immutable project recovery tree has an invalid entry.")
        path = entry.get("path")
        if not isinstance(path, str) or not path.startswith(prefix):
            continue
        entry_type = entry.get("type")
        if entry_type == "tree":
            continue
        if (
            entry_type != "blob"
            or entry.get("mode") != "100644"
            or path in actual
            or not isinstance(entry.get("sha"), str)
            or not re.fullmatch(r"[0-9a-f]{40}", entry["sha"])
        ):
            return None
        actual[path] = entry["sha"]
    if actual != expected_blob_shas:
        return None

    recovered_files = {}
    for full_path, expected_sha in sorted(expected_blob_shas.items()):
        blob_data = await get_json(f"{base_url}/blobs/{expected_sha}")
        if (
            not isinstance(blob_data, dict)
            or blob_data.get("encoding") != "base64"
            or not isinstance(blob_data.get("content"), str)
        ):
            raise RuntimeError("GitHub immutable project recovery blob is not base64 encoded.")
        try:
            raw = base64.b64decode("".join(blob_data["content"].split()), validate=True)
            content = raw.decode("utf-8")
        except (ValueError, UnicodeDecodeError) as error:
            raise RuntimeError("GitHub immutable project recovery blob content is invalid.") from error
        if git_blob_sha(content) != expected_sha:
            raise RuntimeError("GitHub immutable project recovery blob SHA did not match its manifest.")
        recovered_files[full_path[len(prefix):]] = content

    return {"files": recovered_files, "commit": commit_sha, "tree": tree_sha}


async def reconcile_published_project(
    session,
    api_url: str,
    headers: dict[str, str],
    repo: str,
    branch: str,
    root_dir: str,
    files: dict[str, str],
    commit_message: str,
) -> dict | None:
    """Read-only proof that the exact generated file set reached the exact branch.

    A missing or mismatched branch returns None. API errors and truncated trees
    raise because absence/content could not be established. This is safe for a
    successor to call after SUBMISSION_POSSIBLE/OUTCOME_UNKNOWN; a negative
    result is never permission to submit again because a previous sender may
    still be in flight.
    """
    entries = build_github_tree_entries(root_dir, files)
    branch = validate_git_branch_name(branch)
    branch_ref = quote(branch, safe="/")
    base_url = f"{api_url}/repos/{repo}/git"

    async def get_json(url: str, *, missing_is_none: bool = False):
        async with session.get(url, headers=headers) as response:
            body = await response.text()
            if missing_is_none and response.status == 404:
                return None
            if response.status != 200:
                raise RuntimeError(
                    f"GitHub reconciliation GET failed HTTP {response.status}."
                )
            try:
                import json
                return json.loads(body)
            except (ValueError, TypeError) as error:
                raise RuntimeError(
                    "GitHub reconciliation returned invalid JSON."
                ) from error

    ref_data = await get_json(
        f"{base_url}/ref/heads/{branch_ref}", missing_is_none=True
    )
    if ref_data is None:
        return None

    commit_sha = (ref_data.get("object") or {}).get("sha")
    if not isinstance(commit_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
        raise RuntimeError("GitHub reconciliation ref has no valid commit SHA.")

    commit_data = await get_json(f"{base_url}/commits/{commit_sha}")
    if commit_data is None:
        return None
    if commit_data.get("message") != commit_message:
        return None

    tree_sha = (commit_data.get("tree") or {}).get("sha")
    if not isinstance(tree_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", tree_sha):
        raise RuntimeError("GitHub reconciliation commit has no valid tree SHA.")

    tree_data = await get_json(
        f"{base_url}/trees/{tree_sha}?recursive=1"
    )
    if tree_data.get("truncated") is True:
        raise RuntimeError("GitHub reconciliation tree was truncated; exact contents are unproven.")

    expected = {}
    for entry in entries:
        content = entry["content"].encode("utf-8")
        git_blob = b"blob " + str(len(content)).encode("ascii") + b"\0" + content
        expected[entry["path"]] = hashlib.sha1(git_blob).hexdigest()

    actual = {}
    prefix = root_dir.rstrip("/") + "/"
    for entry in tree_data.get("tree", []):
        path = entry.get("path")
        if (
            isinstance(path, str)
            and path.startswith(prefix)
            and entry.get("type") == "blob"
        ):
            actual[path] = entry.get("sha")

    if actual != expected:
        return None

    return {
        "commit": commit_sha,
        "tree": tree_sha,
        "files": len(entries),
        "branch": branch,
        "branch_created": False,
        "reconciled": True,
    }

async def reconcile_published_project_overlay(
    session,
    api_url: str,
    headers: dict[str, str],
    repo: str,
    branch: str,
    root_dir: str,
    files: dict[str, str],
    commit_message: str,
    source_commit_sha: str,
) -> dict | None:
    """Prove a repair commit is an exact overlay of its supplied project files.

    The durable repair snapshot contains main.py and requirements.txt. The
    caller may supply that pair alone or the complete source-derived project
    map when deterministic documentation (README.md) is regenerated. The
    child must have the exact source commit as its sole parent; every changed
    path must be in the supplied map, and every supplied blob must match.
    This keeps unlisted project files and paths outside the project unchanged.
    """
    if not isinstance(repo, str) or not re.fullmatch(
        r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/"
        r"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,98}[A-Za-z0-9])?",
        repo,
    ):
        raise ValueError("repository must be owner/name")
    branch = validate_git_branch_name(branch)
    if not isinstance(source_commit_sha, str) or not re.fullmatch(
        r"[0-9a-f]{40}", source_commit_sha
    ):
        raise ValueError("source_commit_sha must be a lowercase 40-character SHA")
    if not isinstance(commit_message, str) or not commit_message.strip():
        raise ValueError("repair commit message is required")
    if (
        not isinstance(files, dict)
        or not {"main.py", "requirements.txt"}.issubset(files)
    ):
        raise ValueError("repair overlay must include main.py and requirements.txt")

    entries = build_github_tree_entries(root_dir, files)
    expected_paths = {entry["path"] for entry in entries}
    expected_blobs = {
        entry["path"]: ("blob", entry["mode"], git_blob_sha(entry["content"]))
        for entry in entries
    }
    branch_url = (
        f"{api_url.rstrip('/')}/repos/{repo}/git/ref/heads/{quote(branch, safe='/')}"
    )

    async def get_json(url: str):
        async with session.get(url, headers=headers) as response:
            body = await response.text()
            if response.status != 200:
                if response.status == 404:
                    return None
                raise RuntimeError(
                    f"GitHub repair reconciliation GET failed HTTP {response.status}."
                )
            try:
                import json
                return json.loads(body)
            except (ValueError, TypeError) as error:
                raise RuntimeError(
                    "GitHub repair reconciliation returned invalid JSON."
                ) from error

    ref_data = await get_json(branch_url)
    if ref_data is None:
        return None
    commit_sha = (ref_data.get("object") or {}).get("sha")
    if not isinstance(commit_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
        raise RuntimeError("GitHub repair branch has no valid commit SHA.")

    root_url = f"{api_url.rstrip('/')}/repos/{repo}/git"
    commit_data = await get_json(f"{root_url}/commits/{commit_sha}")
    if commit_data is None or commit_data.get("message") != commit_message:
        return None
    parents = commit_data.get("parents")
    if (
        not isinstance(parents, list)
        or len(parents) != 1
        or not isinstance(parents[0], dict)
        or parents[0].get("sha") != source_commit_sha
    ):
        return None

    child_tree_sha = (commit_data.get("tree") or {}).get("sha")
    parent_data = await get_json(f"{root_url}/commits/{source_commit_sha}")
    if parent_data is None:
        return None
    parent_tree_sha = (parent_data.get("tree") or {}).get("sha")
    for tree_sha in (child_tree_sha, parent_tree_sha):
        if not isinstance(tree_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", tree_sha):
            raise RuntimeError("GitHub repair commit has no valid tree SHA.")

    child_tree = await get_json(f"{root_url}/trees/{child_tree_sha}?recursive=1")
    parent_tree = await get_json(f"{root_url}/trees/{parent_tree_sha}?recursive=1")

    def blob_map(payload):
        if (
            not isinstance(payload, dict)
            or payload.get("truncated") is not False
            or not isinstance(payload.get("tree"), list)
        ):
            raise RuntimeError(
                "GitHub repair tree is missing, malformed, or truncated."
            )
        result = {}
        for item in payload["tree"]:
            if not isinstance(item, dict):
                raise RuntimeError("GitHub repair tree contains a malformed entry.")
            entry_type = item.get("type")
            if entry_type == "tree":
                continue
            path = item.get("path")
            sha = item.get("sha")
            mode = item.get("mode")
            valid_mode = (
                entry_type == "blob" and mode in {"100644", "100755", "120000"}
            ) or (entry_type == "commit" and mode == "160000")
            if (
                not isinstance(path, str)
                or not path
                or not isinstance(sha, str)
                or not re.fullmatch(r"[0-9a-f]{40}", sha)
                or not valid_mode
                or path in result
            ):
                raise RuntimeError("GitHub repair tree contains an invalid leaf entry.")
            result[path] = (entry_type, mode, sha)
        return result

    child_blobs = blob_map(child_tree)
    parent_blobs = blob_map(parent_tree)
    changed_paths = {
        path
        for path in set(child_blobs) | set(parent_blobs)
        if child_blobs.get(path) != parent_blobs.get(path)
    }
    if not changed_paths.issubset(expected_paths):
        return None
    if any(child_blobs.get(path) != sha for path, sha in expected_blobs.items()):
        return None

    return {
        "commit": commit_sha,
        "tree": child_tree_sha,
        "parent": source_commit_sha,
        "files": len(expected_paths),
        "changed_files": len(changed_paths),
        "branch": branch,
        "reconciled": True,
    }



async def reconcile_published_project_overlay_at_commit(
    session,
    api_url: str,
    headers: dict[str, str],
    repo: str,
    root_dir: str,
    files: dict[str, str],
    commit_message: str,
    source_commit_sha: str,
    commit_sha: str,
) -> dict | None:
    """Prove an immutable repair commit is an exact child overlay of its source.

    Unlike branch-based reconciliation, this remains usable after the project
    branch advances. It verifies the requested commit SHA, exact sole parent,
    complete child/parent trees, the full changed-path set, and exact repaired
    blobs before returning evidence suitable for fenced-operation recovery.
    """
    if not isinstance(repo, str) or not re.fullmatch(
        r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/"
        r"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,98}[A-Za-z0-9])?",
        repo,
    ):
        raise ValueError("repository must be owner/name")
    if not isinstance(source_commit_sha, str) or not re.fullmatch(
        r"[0-9a-f]{40}", source_commit_sha
    ):
        raise ValueError("source_commit_sha must be a lowercase 40-character SHA")
    if not isinstance(commit_sha, str) or not re.fullmatch(
        r"[0-9a-f]{40}", commit_sha
    ):
        raise ValueError("commit_sha must be a lowercase 40-character SHA")
    if commit_sha == source_commit_sha:
        raise ValueError("repair commit must differ from its source commit")
    if not isinstance(commit_message, str) or not commit_message.strip():
        raise ValueError("repair commit message is required")

    entries = build_github_tree_entries(root_dir, files)
    expected_paths = {entry["path"] for entry in entries}
    expected_blobs = {
        entry["path"]: ("blob", entry["mode"], git_blob_sha(entry["content"]))
        for entry in entries
    }
    root_url = f"{api_url.rstrip('/')}/repos/{repo}/git"

    async def get_json(url: str):
        async with session.get(url, headers=headers) as response:
            body = await response.text()
            if response.status == 404:
                return None
            if response.status != 200:
                raise RuntimeError(
                    f"GitHub immutable repair reconciliation GET failed HTTP {response.status}."
                )
            try:
                import json
                return json.loads(body)
            except (ValueError, TypeError) as error:
                raise RuntimeError(
                    "GitHub immutable repair reconciliation returned invalid JSON."
                ) from error

    child_commit = await get_json(f"{root_url}/commits/{commit_sha}")
    if (
        not isinstance(child_commit, dict)
        or child_commit.get("sha") != commit_sha
        or child_commit.get("message") != commit_message
    ):
        return None
    parents = child_commit.get("parents")
    if (
        not isinstance(parents, list)
        or len(parents) != 1
        or not isinstance(parents[0], dict)
        or parents[0].get("sha") != source_commit_sha
    ):
        return None

    child_tree_sha = (child_commit.get("tree") or {}).get("sha")
    if not isinstance(child_tree_sha, str) or not re.fullmatch(
        r"[0-9a-f]{40}", child_tree_sha
    ):
        raise RuntimeError("GitHub immutable repair commit has no valid tree SHA.")

    parent_commit = await get_json(f"{root_url}/commits/{source_commit_sha}")
    if (
        not isinstance(parent_commit, dict)
        or parent_commit.get("sha") != source_commit_sha
    ):
        return None
    parent_tree_sha = (parent_commit.get("tree") or {}).get("sha")
    if not isinstance(parent_tree_sha, str) or not re.fullmatch(
        r"[0-9a-f]{40}", parent_tree_sha
    ):
        raise RuntimeError("GitHub immutable repair source has no valid tree SHA.")

    async def read_tree(tree_sha: str) -> dict[str, tuple[str, str, str]]:
        payload = await get_json(f"{root_url}/trees/{tree_sha}?recursive=1")
        if (
            not isinstance(payload, dict)
            or payload.get("truncated") is not False
            or not isinstance(payload.get("tree"), list)
        ):
            raise RuntimeError(
                "GitHub immutable repair tree is missing, malformed, or truncated."
            )
        result = {}
        for item in payload["tree"]:
            if not isinstance(item, dict):
                raise RuntimeError("GitHub immutable repair tree contains a malformed entry.")
            if item.get("type") == "tree":
                continue
            path = item.get("path")
            entry_type = item.get("type")
            mode = item.get("mode")
            sha = item.get("sha")
            valid_leaf = (
                entry_type == "blob" and mode in {"100644", "100755", "120000"}
            ) or (entry_type == "commit" and mode == "160000")
            if (
                not isinstance(path, str)
                or not path
                or path in result
                or not valid_leaf
                or not isinstance(sha, str)
                or not re.fullmatch(r"[0-9a-f]{40}", sha)
            ):
                raise RuntimeError("GitHub immutable repair tree contains an invalid leaf.")
            result[path] = (entry_type, mode, sha)
        return result

    child_blobs = await read_tree(child_tree_sha)
    parent_blobs = await read_tree(parent_tree_sha)
    changed_paths = {
        path
        for path in set(child_blobs) | set(parent_blobs)
        if child_blobs.get(path) != parent_blobs.get(path)
    }
    if (
        not changed_paths.issubset(expected_paths)
        or any(child_blobs.get(path) != value for path, value in expected_blobs.items())
    ):
        return None

    return {
        "commit": commit_sha,
        "tree": child_tree_sha,
        "parent": source_commit_sha,
        "files": len(expected_paths),
        "changed_files": len(changed_paths),
        "reconciled": True,
    }
