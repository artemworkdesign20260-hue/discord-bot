"""Atomic multi-file publication to a GitHub branch using the Git Database API.

All generated files are written into one tree and one commit. The branch ref is
updated only after GitHub has accepted the complete commit.
"""
from pathlib import PurePosixPath
from urllib.parse import quote
import hashlib
import json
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

    if any(not isinstance(filename, str) or not filename.strip() for filename in files):
        raise ValueError("Назва файлу проєкту порожня або некоректна.")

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



def github_publish_fingerprint(
    repo: str,
    branch: str,
    root_dir: str,
    files: dict[str, str],
    commit_message: str,
    base_commit_sha: str,
    *,
    base_branch: str | None = None,
    base_tree_sha: str | None = None,
    branch_exists: bool | None = None,
) -> str:
    """Return a versioned digest for the exact GitHub publish request.

    File contents are included only in the in-memory canonical payload and
    never returned or logged. The digest binds the generated file manifest
    to its target repository, branch, root, base commit, and commit message.
    """
    if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError("Некоректний репозиторій GitHub для відбитка публікації.")
    branch = validate_git_branch_name(branch)
    if not isinstance(commit_message, str) or not commit_message:
        raise ValueError("Порожнє повідомлення коміту GitHub.")
    if not isinstance(base_commit_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", base_commit_sha):
        raise ValueError("Некоректний базовий SHA коміту GitHub.")
    if base_tree_sha is not None and (
        not isinstance(base_tree_sha, str)
        or not re.fullmatch(r"[0-9a-f]{40}", base_tree_sha)
    ):
        raise ValueError("Некоректний базовий SHA дерева GitHub.")
    if branch_exists is not None and not isinstance(branch_exists, bool):
        raise ValueError("Ознака існування цільової гілки має бути логічною.")
    if (base_branch is None) != (base_tree_sha is None):
        raise ValueError("Базова гілка та SHA дерева мають задаватися разом.")
    if branch_exists is not None and base_branch is None:
        raise ValueError("Ознака існування гілки потребує повної зафіксованої основи.")
    if base_branch is not None and branch_exists is None:
        raise ValueError("Для зафіксованої основи потрібна ознака існування гілки.")
    if base_branch is not None:
        base_branch = validate_git_branch_name(base_branch)
        if branch_exists and base_branch != branch:
            raise ValueError("Для наявної цільової гілки базова гілка має збігатися з нею.")
        if not branch_exists and base_branch == branch:
            raise ValueError("Для нової цільової гілки потрібна окрема базова гілка.")
    entries = build_github_tree_entries(root_dir, files)
    manifest = [
        {"path": entry["path"], "mode": entry["mode"], "type": entry["type"], "content": entry["content"]}
        for entry in entries
    ]
    canonical = {
        "version": "github-publish-v1",
        "repository": repo,
        "branch": branch,
        "root_dir": root_dir,
        "base_commit_sha": base_commit_sha,
        "base_branch": validate_git_branch_name(base_branch) if base_branch is not None else None,
        "base_tree_sha": base_tree_sha,
        "branch_exists": branch_exists,
        "commit_message": commit_message,
        "files": manifest,
    }
    encoded = json.dumps(
        canonical,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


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

    # Publish only after the complete commit exists. Existing branches use
    # a non-forced fast-forward update, which rejects many stale-base writes
    # but is not a provider-side lease token or an expected-old-SHA CAS.
    # New project branches are created at the finished commit, so no
    # empty/partial branch becomes visible.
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
        # A successful HTTP status is not the final proof consumed by the
        # caller. Read the ref back and require the exact commit before
        # returning a publish result or allowing the Render stage to proceed.
        try:
            current_ref = await request_json(
                "GET", f"{base_url}/ref/heads/{branch_ref}"
            )
        except Exception as verify_error:
            raise RuntimeError(
                "GitHub accepted the ref update but read-back failed; "
                "publication outcome is uncertain and must be reconciled "
                "before retrying. No Render service was created."
            ) from verify_error
        current_sha = (current_ref.get("object") or {}).get("sha")
        if current_sha != new_commit_sha:
            raise RuntimeError(
                "GitHub accepted the ref update but read-back did not confirm "
                "the expected project commit; publication requires inspection. "
                "No Render service was created."
            )


    return {
        "commit": new_commit_sha,
        "tree": tree_sha,
        "files": len(entries),
        "branch": branch,
        "branch_created": not branch_exists,
    }


from dataclasses import dataclass


@dataclass(frozen=True)
class PreparedGitHubPublish:
    """Immutable, read-only preflight snapshot for one exact GitHub publish."""

    repo: str
    branch: str
    root_dir: str
    commit_message: str
    branch_exists: bool
    base_branch: str
    base_commit_sha: str
    base_tree_sha: str
    files: tuple[tuple[str, str], ...]
    tree_entries: tuple[tuple[str, str, str, str], ...]
    fingerprint_version: str
    request_fingerprint: str


async def _github_request_json(session, headers, method: str, url: str, *, payload=None):
    """Make one GitHub JSON request without persisting or exposing its body."""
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
                f"GitHub prepared publish failed at {method} ({response.status}); "
                f"request ID: {safe_id}."
            )
        try:
            return json.loads(body)
        except (ValueError, TypeError) as error:
            raise RuntimeError(
                f"GitHub returned invalid JSON for {method}; reconcile provider state."
            ) from error


async def _verify_prepared_github_commit(
    session, headers, base_url: str, plan: PreparedGitHubPublish,
    commit_sha: str, tree_sha: str,
) -> None:
    """Verify commit ancestry and every generated blob before confirming success."""
    commit = await _github_request_json(
        session, headers, "GET", f"{base_url}/commits/{commit_sha}"
    )
    parents = commit.get("parents") if isinstance(commit, dict) else None
    commit_tree = commit.get("tree") if isinstance(commit, dict) else None
    observed_tree = (
        commit_tree.get("sha") if isinstance(commit_tree, dict) else None
    )
    if (
        not isinstance(parents, list)
        or len(parents) != 1
        or not isinstance(parents[0], dict)
        or parents[0].get("sha") != plan.base_commit_sha
        or observed_tree != tree_sha
    ):
        raise RuntimeError(
            "GitHub commit read-back did not confirm the captured parent and tree; "
            "operation outcome requires Ledger reconciliation."
        )

    tree = await _github_request_json(
        session, headers, "GET", f"{base_url}/trees/{tree_sha}?recursive=1"
    )
    tree_items = tree.get("tree") if isinstance(tree, dict) else None
    if (
        not isinstance(tree, dict)
        or tree.get("truncated") is not False
        or not isinstance(tree_items, list)
    ):
        raise RuntimeError(
            "GitHub tree read-back was incomplete; operation outcome requires "
            "Ledger reconciliation."
        )
    observed = {}
    for item in tree_items:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("path"), str)
            or not item["path"]
            or not isinstance(item.get("mode"), str)
            or item["mode"] not in {"100644", "100755", "040000", "160000", "120000"}
            or not isinstance(item.get("type"), str)
            or item["type"] not in {"blob", "tree", "commit"}
            or not isinstance(item.get("sha"), str)
            or not re.fullmatch(r"[0-9a-f]{40}", item["sha"])
        ):
            raise RuntimeError(
                "GitHub tree read-back contained a malformed entry; operation "
                "outcome requires Ledger reconciliation."
            )
        path = item["path"]
        if path in observed:
            raise RuntimeError(
                "GitHub tree read-back contained a duplicate path; operation "
                "outcome requires Ledger reconciliation."
            )
        observed[path] = item

    expected_paths = {entry[0] for entry in plan.tree_entries}
    project_prefix = plan.root_dir.rstrip("/") + "/"
    for observed_path in observed:
        if (
            observed_path.startswith(project_prefix)
            and observed_path not in expected_paths
            and not any(expected.startswith(observed_path + "/") for expected in expected_paths)
        ):
            raise RuntimeError(
                "GitHub tree read-back contained an unexpected path inside the generated "
                "project; operation outcome requires Ledger reconciliation."
            )

    for path, mode, kind, content in plan.tree_entries:
        item = observed.get(path)
        raw = content.encode("utf-8")
        expected_blob_sha = hashlib.sha1(
            b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw
        ).hexdigest()
        if (
            not isinstance(item, dict)
            or item.get("mode") != mode
            or item.get("type") != kind
            or item.get("sha") != expected_blob_sha
        ):
            raise RuntimeError(
                "GitHub tree read-back did not confirm the exact generated file "
                "manifest; operation outcome requires Ledger reconciliation."
            )


async def prepare_github_publish(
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
) -> PreparedGitHubPublish:
    """Perform read-only GitHub preflight and freeze the exact request identity.

    No Git object is created and no ref is mutated by this function.
    """
    entries = build_github_tree_entries(root_dir, files)
    branch = validate_git_branch_name(branch)
    if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError("Invalid GitHub repository.")
    if not isinstance(commit_message, str) or not commit_message:
        raise ValueError("Empty GitHub commit message.")

    base_url = f"{api_url}/repos/{repo}/git"
    branch_ref = quote(branch, safe="/")
    branch_exists = True
    try:
        ref_data = await _github_request_json(
            session, headers, "GET", f"{base_url}/ref/heads/{branch_ref}"
        )
        captured_base_branch = branch
    except RuntimeError as error:
        if not create_branch_if_missing or "(404)" not in str(error):
            raise
        if not isinstance(base_branch, str) or not base_branch.strip():
            raise ValueError("base_branch is required when creating a project branch.") from error
        captured_base_branch = validate_git_branch_name(base_branch)
        branch_exists = False
        ref_data = await _github_request_json(
            session, headers, "GET",
            f"{base_url}/ref/heads/{quote(captured_base_branch, safe='/')}",
        )

    base_sha = (ref_data.get("object") or {}).get("sha")
    if not isinstance(base_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", base_sha):
        raise RuntimeError("GitHub did not return a valid captured base commit SHA.")
    commit_data = await _github_request_json(
        session, headers, "GET", f"{base_url}/commits/{base_sha}"
    )
    base_tree_sha = (commit_data.get("tree") or {}).get("sha")
    if not isinstance(base_tree_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", base_tree_sha):
        raise RuntimeError("GitHub did not return a valid captured base tree SHA.")

    frozen_files = tuple(sorted(files.items()))
    fingerprint = github_publish_fingerprint(
        repo, branch, root_dir, dict(frozen_files), commit_message, base_sha,
        base_branch=captured_base_branch, base_tree_sha=base_tree_sha,
        branch_exists=branch_exists,
    )
    frozen_entries = tuple(
        (entry["path"], entry["mode"], entry["type"], entry["content"])
        for entry in entries
    )
    return PreparedGitHubPublish(
        repo=repo,
        branch=branch,
        root_dir=root_dir,
        commit_message=commit_message,
        branch_exists=branch_exists,
        base_branch=captured_base_branch,
        base_commit_sha=base_sha,
        base_tree_sha=base_tree_sha,
        files=frozen_files,
        tree_entries=frozen_entries,
        fingerprint_version="github-publish-v1",
        request_fingerprint=fingerprint,
    )


async def publish_prepared_github_plan(
    session,
    api_url: str,
    headers: dict[str, str],
    plan: PreparedGitHubPublish,
) -> dict:
    """Submit exactly one prepared request; never refresh or replace its base."""
    if not isinstance(plan, PreparedGitHubPublish):
        raise TypeError("plan must be a PreparedGitHubPublish")
    if plan.fingerprint_version != "github-publish-v1":
        raise ValueError("Unsupported prepared GitHub publish fingerprint version.")
    if plan.branch_exists and plan.base_branch != plan.branch:
        raise ValueError("Existing-branch plan must capture that same target branch.")
    if not plan.branch_exists and plan.base_branch == plan.branch:
        raise ValueError("New-branch plan must capture a distinct base branch.")
    recomputed = github_publish_fingerprint(
        plan.repo, plan.branch, plan.root_dir, dict(plan.files),
        plan.commit_message, plan.base_commit_sha,
        base_branch=plan.base_branch, base_tree_sha=plan.base_tree_sha,
        branch_exists=plan.branch_exists,
    )
    if recomputed != plan.request_fingerprint:
        raise ValueError("Prepared GitHub publish plan fingerprint mismatch.")
    expected_entries = tuple(
        (entry["path"], entry["mode"], entry["type"], entry["content"])
        for entry in build_github_tree_entries(plan.root_dir, dict(plan.files))
    )
    if expected_entries != plan.tree_entries:
        raise ValueError("Prepared GitHub publish tree manifest mismatch.")

    base_url = f"{api_url}/repos/{plan.repo}/git"
    entries = [
        {"path": path, "mode": mode, "type": kind, "content": value}
        for path, mode, kind, value in plan.tree_entries
    ]
    tree_data = await _github_request_json(
        session, headers, "POST", f"{base_url}/trees",
        payload={"base_tree": plan.base_tree_sha, "tree": entries},
    )
    tree_sha = tree_data.get("sha")
    if not isinstance(tree_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", tree_sha):
        raise RuntimeError("GitHub did not return a valid new tree SHA.")
    commit_data = await _github_request_json(
        session, headers, "POST", f"{base_url}/commits",
        payload={
            "message": plan.commit_message,
            "tree": tree_sha,
            "parents": [plan.base_commit_sha],
        },
    )
    commit_sha = commit_data.get("sha")
    if not isinstance(commit_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
        raise RuntimeError("GitHub did not return a valid new commit SHA.")

    branch_ref = quote(plan.branch, safe="/")
    if plan.branch_exists:
        method = "PATCH"
        url = f"{base_url}/refs/heads/{branch_ref}"
        payload = {"sha": commit_sha, "force": False}
    else:
        method = "POST"
        url = f"{base_url}/refs"
        payload = {"ref": f"refs/heads/{plan.branch}", "sha": commit_sha}

    # Do not retry or reconcile here after cancellation/ambiguous outcomes.
    # The durable Ledger successor owns read-only reconciliation.
    await _github_request_json(session, headers, method, url, payload=payload)
    current_ref = await _github_request_json(
        session, headers, "GET", f"{base_url}/ref/heads/{branch_ref}"
    )
    observed_sha = (current_ref.get("object") or {}).get("sha")
    if observed_sha != commit_sha:
        raise RuntimeError(
            "GitHub ref read-back did not confirm the prepared commit; "
            "operation outcome requires Ledger reconciliation."
        )
    await _verify_prepared_github_commit(
        session, headers, base_url, plan, commit_sha, tree_sha
    )
    return {
        "commit": commit_sha,
        "tree": tree_sha,
        "files": len(plan.tree_entries),
        "branch": plan.branch,
        "branch_created": not plan.branch_exists,
        "base_commit": plan.base_commit_sha,
        "request_fingerprint": plan.request_fingerprint,
        "fingerprint_version": plan.fingerprint_version,
    }
