"""Atomic multi-file publication to a GitHub branch using the Git Database API.

All generated files are written into one tree and one commit. The branch ref is
updated only after GitHub has accepted the complete commit.
"""
from pathlib import PurePosixPath
from urllib.parse import quote


def build_github_tree_entries(root_dir: str, files: dict[str, str]) -> list[dict[str, str]]:
    """Validate generated paths and produce Git tree entries under root_dir."""
    if not isinstance(root_dir, str) or not root_dir.strip():
        raise ValueError("Каталог проєкту GitHub порожній.")

    root = PurePosixPath(root_dir)
    if not root.parts or root.is_absolute() or any(part in {"", ".", ".."} for part in root.parts):
        raise ValueError("Некоректний кореневий каталог проєкту.")

    if not isinstance(files, dict) or not files:
        raise ValueError("Немає файлів для публікації в GitHub.")

    entries = []
    seen = set()
    for filename, content in sorted(files.items()):
        if not isinstance(filename, str) or not filename.strip():
            raise ValueError("Назва файлу проєкту порожня або некоректна.")
        relative = PurePosixPath(filename)
        if (
            not relative.parts
            or relative.is_absolute()
            or "\\" in filename
            or any(part in {"", ".", ".."} for part in relative.parts)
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

    return entries


async def publish_files_atomically(
    session,
    api_url: str,
    headers: dict[str, str],
    repo: str,
    branch: str,
    root_dir: str,
    files: dict[str, str],
    commit_message: str,
) -> dict:
    """Create one tree and one commit, then atomically advance the branch ref."""
    entries = build_github_tree_entries(root_dir, files)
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

    ref_data = await request_json(
        "GET", f"{base_url}/ref/heads/{branch_ref}"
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

    # This is the only operation that changes the branch. force=False protects
    # commits pushed by another writer since we read the base ref.
    await request_json(
        "PATCH",
        f"{base_url}/refs/heads/{branch_ref}",
        payload={"sha": new_commit_sha, "force": False},
    )

    return {
        "commit": new_commit_sha,
        "tree": tree_sha,
        "files": len(entries),
        "branch": branch,
    }
