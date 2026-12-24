"""Verify the immutable image artifact emitted by the trusted sandbox workflow."""
from __future__ import annotations

import io
import json
import re
import zipfile
from urllib.parse import urlsplit


class GeneratedImageEvidenceError(RuntimeError):
    """The trusted sandbox run did not provide verifiable immutable image evidence."""


def _positive_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


async def fetch_generated_project_image_evidence(
    session,
    api_url: str,
    headers: dict[str, str],
    repository: str,
    branch: str,
    commit_sha: str,
    run_id: int,
    run_attempt: int,
    *,
    workflow_repository: str = "artemworkdesign20260-hue/discord-bot",
    max_archive_bytes: int = 1_048_576,
) -> dict:
    """Download and validate one exact run-scoped GHCR digest evidence artifact.

    The artifact is accepted only when its name, owning workflow run, source
    repository, project branch/SHA, run attempt, image namespace, platform and
    digest all match the trusted sandbox result. Any ambiguity fails closed.
    """
    if not isinstance(repository, str) or not re.fullmatch(
        r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository
    ):
        raise ValueError("repository must be owner/name")
    if not isinstance(workflow_repository, str) or not re.fullmatch(
        r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", workflow_repository
    ):
        raise ValueError("workflow_repository must be owner/name")
    if not isinstance(branch, str) or not re.fullmatch(
        r"generated-projects/order_[0-9]+_[0-9a-f]{6}", branch
    ):
        raise ValueError("branch is not a valid generated-project branch")
    if not isinstance(commit_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
        raise ValueError("commit_sha must be a lowercase 40-character SHA")
    if not _positive_int(run_id) or not _positive_int(run_attempt):
        raise ValueError("run identity must contain positive integer ID and attempt")
    if (
        isinstance(max_archive_bytes, bool)
        or not isinstance(max_archive_bytes, int)
        or max_archive_bytes <= 0
        or max_archive_bytes > 8 * 1024 * 1024
    ):
        raise ValueError("max_archive_bytes is outside the safe range")

    root = api_url.rstrip("/")
    artifacts_url = f"{root}/repos/{workflow_repository}/actions/runs/{run_id}/artifacts"
    # Scan every page before accepting exactly one match. Checking only the
    # first 100 artifacts could miss a duplicate on a later page and would make
    # the result depend on GitHub's ordering.
    all_artifacts = []
    page = 1
    while True:
        async with session.get(
            artifacts_url,
            headers=headers,
            params={"per_page": "100", "page": str(page)},
        ) as response:
            if response.status != 200:
                raise GeneratedImageEvidenceError(
                    f"GitHub artifact lookup returned HTTP {response.status}"
                )
            payload = await response.json()

        if not isinstance(payload, dict) or not isinstance(payload.get("artifacts"), list):
            raise GeneratedImageEvidenceError("GitHub returned an invalid artifact list")
        page_artifacts = payload["artifacts"]
        all_artifacts.extend(page_artifacts)
        if len(page_artifacts) < 100:
            break
        page += 1
        if page > 1000:
            raise GeneratedImageEvidenceError("GitHub artifact list exceeds the safe page limit")

    expected_name = f"grox-image-evidence-{commit_sha}"
    matches = [
        item for item in all_artifacts
        if isinstance(item, dict)
        and item.get("name") == expected_name
        and item.get("expired") is False
        and isinstance(item.get("workflow_run"), dict)
        and _positive_int(item["workflow_run"].get("id"))
        and item["workflow_run"].get("id") == run_id
    ]
    if len(matches) != 1:
        raise GeneratedImageEvidenceError(
            "the exact sandbox run must contain exactly one unexpired image-evidence artifact"
        )

    artifact = matches[0]
    artifact_id = artifact.get("id")
    artifact_size = artifact.get("size_in_bytes")
    download_url = artifact.get("archive_download_url")
    if (
        not _positive_int(artifact_id)
        or isinstance(artifact_size, bool)
        or not isinstance(artifact_size, int)
        or artifact_size <= 0
        or artifact_size > max_archive_bytes
        or not isinstance(download_url, str)
    ):
        raise GeneratedImageEvidenceError("sandbox image artifact metadata is invalid")

    try:
        parsed_url = urlsplit(download_url)
        parsed_port = parsed_url.port
    except ValueError as error:
        raise GeneratedImageEvidenceError("sandbox image artifact download URL is malformed") from error
    expected_path = f"/repos/{workflow_repository}/actions/artifacts/{artifact_id}/zip"
    if (
        parsed_url.scheme != "https"
        or parsed_url.hostname != "api.github.com"
        or parsed_port not in (None, 443)
        or parsed_url.username is not None
        or parsed_url.password is not None
        or parsed_url.path != expected_path
        or parsed_url.query
        or parsed_url.fragment
    ):
        raise GeneratedImageEvidenceError("sandbox image artifact download URL is not trusted")

    # Artifact downloads redirect from api.github.com to temporary Azure
    # Blob Storage URLs. Validate each hop and never forward GitHub credentials
    # to the storage host.
    current_url = download_url
    request_headers = headers
    for redirect_count in range(4):
        async with session.get(
            current_url,
            headers=request_headers,
            allow_redirects=False,
        ) as response:
            if response.status in {301, 302, 303, 307, 308}:
                location = response.headers.get("Location")
                if redirect_count >= 3 or not isinstance(location, str) or not location:
                    raise GeneratedImageEvidenceError(
                        "sandbox image artifact redirect chain is invalid"
                    )
                try:
                    redirected = urlsplit(location)
                    redirected_port = redirected.port
                except ValueError as error:
                    raise GeneratedImageEvidenceError(
                        "sandbox image artifact redirect URL is malformed"
                    ) from error
                hostname = (redirected.hostname or "").lower()
                if (
                    redirected.scheme != "https"
                    or not hostname.endswith(".blob.core.windows.net")
                    or redirected_port not in (None, 443)
                    or redirected.username is not None
                    or redirected.password is not None
                    or not redirected.path.startswith("/")
                    or redirected.fragment
                ):
                    raise GeneratedImageEvidenceError(
                        "sandbox image artifact redirect destination is not trusted"
                    )
                current_url = location
                request_headers = {}
                continue
            if response.status != 200:
                raise GeneratedImageEvidenceError(
                    f"GitHub image artifact download returned HTTP {response.status}"
                )
            content_length = response.headers.get("Content-Length")
            if content_length:
                try:
                    if int(content_length) > max_archive_bytes:
                        raise GeneratedImageEvidenceError("sandbox image artifact is too large")
                except ValueError as error:
                    raise GeneratedImageEvidenceError(
                        "sandbox image artifact has invalid content length"
                    ) from error
            chunks = []
            total_bytes = 0
            async for chunk in response.content.iter_chunked(65_536):
                total_bytes += len(chunk)
                if total_bytes > max_archive_bytes:
                    raise GeneratedImageEvidenceError(
                        "sandbox image artifact exceeds the streaming size limit"
                    )
                chunks.append(chunk)
            archive_bytes = b"".join(chunks)
            break
    else:
        raise GeneratedImageEvidenceError(
            "sandbox image artifact redirect limit exceeded"
        )

    if not isinstance(archive_bytes, bytes) or not archive_bytes:
        raise GeneratedImageEvidenceError("sandbox image artifact is empty")
    if len(archive_bytes) > max_archive_bytes:
        raise GeneratedImageEvidenceError("sandbox image artifact exceeds the size limit")

    try:
        with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
            entries = archive.infolist()
            if len(entries) != 1:
                raise GeneratedImageEvidenceError(
                    "sandbox image artifact must contain exactly one file"
                )
            entry = entries[0]
            if (
                entry.filename != "evidence.json"
                or entry.is_dir()
                or entry.file_size <= 0
                or entry.file_size > 16_384
                or entry.flag_bits & 0x1
                or entry.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
            ):
                raise GeneratedImageEvidenceError("sandbox image artifact contents are invalid")
            raw = archive.read(entry)
    except (zipfile.BadZipFile, OSError, RuntimeError) as error:
        raise GeneratedImageEvidenceError("sandbox image artifact is not a valid ZIP archive") from error

    try:
        evidence = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise GeneratedImageEvidenceError("sandbox image evidence is not valid UTF-8 JSON") from error

    if not isinstance(evidence, dict):
        raise GeneratedImageEvidenceError("sandbox image evidence must be a JSON object")

    owner = repository.split("/", 1)[0].lower()
    expected_image_name = f"ghcr.io/{owner}/grox-generated-projects"
    digest = evidence.get("image_digest")
    if (
        not _positive_int(evidence.get("schema_version"))
        or evidence.get("schema_version") != 1
        or not _positive_int(evidence.get("workflow_run_id"))
        or not _positive_int(evidence.get("run_attempt"))
    ):
        raise GeneratedImageEvidenceError("sandbox image evidence has invalid numeric identity fields")

    expected = {
        "schema_version": 1,
        "repository": repository,
        "project_branch": branch,
        "project_commit_sha": commit_sha,
        "workflow_run_id": run_id,
        "run_attempt": run_attempt,
        "platform": "linux/amd64",
        "sandbox_conclusion": "success",
    }
    for key, value in expected.items():
        if evidence.get(key) != value:
            raise GeneratedImageEvidenceError(
                f"sandbox image evidence does not match expected {key}"
            )
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise GeneratedImageEvidenceError("sandbox image digest is invalid")
    if evidence.get("image_ref") != f"{expected_image_name}@{digest}":
        raise GeneratedImageEvidenceError("sandbox image reference does not match its digest")

    return {
        "image_ref": evidence["image_ref"],
        "image_digest": digest,
        "artifact_id": artifact_id,
        "workflow_run_id": run_id,
        "run_attempt": run_attempt,
        "project_commit_sha": commit_sha,
        "platform": "linux/amd64",
    }
