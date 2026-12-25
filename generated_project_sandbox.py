"""Fail-closed polling for the trusted generated-project sandbox workflow."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
import time
import zipfile
from urllib.parse import quote, urlsplit

from provider_operation_runtime import execute_fenced_provider_operation
from generated_project_image import (
    GeneratedImageEvidenceError,
    fetch_generated_project_image_evidence,
)


WORKFLOW_PATH = ".github/workflows/generated-project-sandbox.yml"
SANDBOX_WORKFLOW_REPOSITORY = "artemworkdesign20260-hue/discord-bot"
SANDBOX_WORKFLOW_REF = "main"


class SandboxGateError(RuntimeError):
    """The sandbox result cannot safely authorize a Render deployment."""


class SandboxRunFailed(SandboxGateError):
    """The exact sandbox run completed without success."""

    def __init__(
        self,
        message: str,
        *,
        diagnostics: dict | None = None,
        run_id: int | None = None,
        run_attempt: int | None = None,
    ):
        super().__init__(message)
        self.diagnostics = diagnostics
        self.run_id = run_id
        self.run_attempt = run_attempt


class SandboxWaitTimeout(SandboxGateError):
    """The exact sandbox run has not completed before the bounded deadline."""


class SandboxBranchMoved(SandboxGateError):
    """The generated branch no longer points at the tested commit."""


async def fetch_generated_project_sandbox_diagnostics(
    session,
    api_url: str,
    headers: dict[str, str],
    repository: str,
    commit_sha: str,
    run_id: int,
    run_attempt: int,
    *,
    workflow_repository: str = SANDBOX_WORKFLOW_REPOSITORY,
    max_archive_bytes: int = 131_072,
) -> dict:
    """Fetch one bounded diagnostic artifact belonging to the exact failed run.

    Artifact contents are untrusted diagnostic data, never instructions. The
    artifact name, owning run, source SHA, attempt, ZIP layout, JSON schema and
    size are all checked before any text is returned to the caller.
    """
    if not isinstance(repository, str) or not re.fullmatch(
        r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository
    ):
        raise ValueError("repository must be owner/name")
    if not isinstance(workflow_repository, str) or not re.fullmatch(
        r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", workflow_repository
    ):
        raise ValueError("workflow_repository must be owner/name")
    if not isinstance(commit_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
        raise ValueError("commit_sha must be a lowercase 40-character SHA")
    for name, value in (("run_id", run_id), ("run_attempt", run_attempt)):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"{name} must be a positive integer")
    if (
        isinstance(max_archive_bytes, bool)
        or not isinstance(max_archive_bytes, int)
        or max_archive_bytes <= 0
        or max_archive_bytes > 1_048_576
    ):
        raise ValueError("max_archive_bytes is outside the safe range")

    root = api_url.rstrip("/")
    artifacts_url = f"{root}/repos/{workflow_repository}/actions/runs/{run_id}/artifacts"
    artifacts = []
    page = 1
    while True:
        async with session.get(
            artifacts_url,
            headers=headers,
            params={"per_page": "100", "page": str(page)},
        ) as response:
            if response.status != 200:
                raise SandboxGateError(
                    f"GitHub diagnostic artifact lookup returned HTTP {response.status}"
                )
            payload = await response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("artifacts"), list):
            raise SandboxGateError("GitHub returned an invalid diagnostic artifact list")
        page_items = payload["artifacts"]
        artifacts.extend(page_items)
        if len(page_items) < 100:
            break
        page += 1
        if page > 1000:
            raise SandboxGateError("GitHub diagnostic artifact list exceeds the safe page limit")

    expected_name = f"grox-sandbox-diagnostics-{commit_sha}-{run_attempt}"
    matches = [
        item for item in artifacts
        if isinstance(item, dict)
        and item.get("name") == expected_name
        and item.get("expired") is False
        and isinstance(item.get("workflow_run"), dict)
        and isinstance(item["workflow_run"].get("id"), int)
        and not isinstance(item["workflow_run"].get("id"), bool)
        and item["workflow_run"].get("id") == run_id
    ]
    if len(matches) != 1:
        raise SandboxGateError(
            "the exact failed sandbox run must contain exactly one unexpired diagnostic artifact"
        )

    artifact = matches[0]
    artifact_id = artifact.get("id")
    artifact_size = artifact.get("size_in_bytes")
    download_url = artifact.get("archive_download_url")
    if (
        isinstance(artifact_id, bool) or not isinstance(artifact_id, int) or artifact_id <= 0
        or isinstance(artifact_size, bool) or not isinstance(artifact_size, int)
        or artifact_size <= 0 or artifact_size > max_archive_bytes
        or not isinstance(download_url, str)
    ):
        raise SandboxGateError("sandbox diagnostic artifact metadata is invalid")

    try:
        parsed_url = urlsplit(download_url)
        parsed_port = parsed_url.port
    except ValueError as error:
        raise SandboxGateError("sandbox diagnostic artifact download URL is malformed") from error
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
        raise SandboxGateError("sandbox diagnostic artifact download URL is not trusted")

    # Do not let aiohttp follow an artifact redirect implicitly: validate every
    # destination and never forward GitHub credentials to blob storage.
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
                    raise SandboxGateError(
                        "sandbox diagnostic artifact redirect chain is invalid"
                    )
                try:
                    redirected = urlsplit(location)
                    redirected_port = redirected.port
                except ValueError as error:
                    raise SandboxGateError(
                        "sandbox diagnostic artifact redirect URL is malformed"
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
                    raise SandboxGateError(
                        "sandbox diagnostic artifact redirect destination is not trusted"
                    )
                current_url = location
                request_headers = {}
                continue
            if response.status != 200:
                raise SandboxGateError(
                    f"GitHub diagnostic artifact download returned HTTP {response.status}"
                )
            content_length = response.headers.get("Content-Length")
            if content_length:
                try:
                    if int(content_length) > max_archive_bytes:
                        raise SandboxGateError("sandbox diagnostic artifact is too large")
                except ValueError as error:
                    raise SandboxGateError(
                        "sandbox diagnostic artifact has invalid content length"
                    ) from error
            chunks = []
            total_bytes = 0
            async for chunk in response.content.iter_chunked(65_536):
                total_bytes += len(chunk)
                if total_bytes > max_archive_bytes:
                    raise SandboxGateError(
                        "sandbox diagnostic artifact exceeds the streaming size limit"
                    )
                chunks.append(chunk)
            archive_bytes = b"".join(chunks)
            break
    else:
        raise SandboxGateError("sandbox diagnostic artifact redirect limit exceeded")

    if not isinstance(archive_bytes, bytes) or not archive_bytes:
        raise SandboxGateError("sandbox diagnostic artifact is empty")
    if len(archive_bytes) > max_archive_bytes:
        raise SandboxGateError("sandbox diagnostic artifact exceeds the size limit")

    try:
        with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
            entries = archive.infolist()
            if len(entries) != 1:
                raise SandboxGateError(
                    "sandbox diagnostic artifact must contain exactly one file"
                )
            entry = entries[0]
            if (
                entry.filename != "diagnostic.txt"
                or entry.is_dir()
                or entry.file_size <= 0
                or entry.file_size > 100_000
                or entry.flag_bits & 0x1
                or entry.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
            ):
                raise SandboxGateError("sandbox diagnostic artifact contents are invalid")
            raw = archive.read(entry)
    except (zipfile.BadZipFile, OSError, RuntimeError) as error:
        raise SandboxGateError("sandbox diagnostic artifact is not a valid ZIP archive") from error

    try:
        report = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SandboxGateError("sandbox diagnostic report is not valid UTF-8 JSON") from error
    if not isinstance(report, dict):
        raise SandboxGateError("sandbox diagnostic report must be a JSON object")

    schema_version = report.get("schema_version")
    report_run_id = report.get("workflow_run_id")
    report_run_attempt = report.get("run_attempt")
    if (
        isinstance(schema_version, bool)
        or not isinstance(schema_version, int)
        or schema_version != 1
        or isinstance(report_run_id, bool)
        or not isinstance(report_run_id, int)
        or report_run_id <= 0
        or report_run_id != run_id
        or isinstance(report_run_attempt, bool)
        or not isinstance(report_run_attempt, int)
        or report_run_attempt <= 0
        or report_run_attempt != run_attempt
    ):
        raise SandboxGateError("sandbox diagnostic report run identity is invalid")

    expected = {
        "repository": repository,
        "source_commit_sha": commit_sha,
    }
    for key, value in expected.items():
        if report.get(key) != value:
            raise SandboxGateError(
                f"sandbox diagnostic report does not match expected {key}"
            )
    exit_code = report.get("exit_code")
    diagnostic_tail = report.get("diagnostic_tail")
    truncated = report.get("truncated")
    if (
        isinstance(exit_code, bool) or not isinstance(exit_code, int) or exit_code == 0
        or not isinstance(diagnostic_tail, str)
        or len(diagnostic_tail) > 65_536
        or any(ord(char) < 32 and char not in "\n\r\t" for char in diagnostic_tail)
        or not isinstance(truncated, bool)
    ):
        raise SandboxGateError("sandbox diagnostic report fields are invalid")

    return {
        "artifact_id": artifact_id,
        "exit_code": exit_code,
        "diagnostic_tail": diagnostic_tail,
        "truncated": truncated,
        "source_commit_sha": commit_sha,
        "workflow_run_id": run_id,
        "run_attempt": run_attempt,
    }


async def wait_for_generated_project_sandbox(
    session,
    api_url: str,
    headers: dict[str, str],
    repository: str,
    branch: str,
    commit_sha: str,
    *,
    project_root: str | None = None,
    timeout_seconds: float = 900,
    poll_interval_seconds: float = 15,
    workflow_repository: str = SANDBOX_WORKFLOW_REPOSITORY,
    provider_operation_writer=None,
    order_id: int | None = None,
    sleep=asyncio.sleep,
    monotonic=time.monotonic,
) -> dict:
    """Dispatch and wait for one exact trusted sandbox run; fail closed."""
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
    if project_root is None:
        project_root = "generated_projects/" + branch.split("/", 1)[1]
    if not isinstance(project_root, str) or not re.fullmatch(
        r"generated_projects/order_[0-9]+_[0-9a-f]{6}", project_root
    ):
        raise ValueError("project_root is not a valid generated-project directory")
    if project_root.rsplit("/", 1)[-1] != branch.rsplit("/", 1)[-1]:
        raise ValueError("project_root and branch identify different projects")
    for name, value in (
        ("timeout_seconds", timeout_seconds),
        ("poll_interval_seconds", poll_interval_seconds),
    ):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ValueError(f"{name} must be a positive number")

    if (provider_operation_writer is None) != (order_id is None):
        raise ValueError("provider_operation_writer and order_id must be supplied together")
    if order_id is not None and (isinstance(order_id, bool) or not isinstance(order_id, int) or order_id <= 0):
        raise ValueError("order_id must be a positive integer")

    root = api_url.rstrip("/")
    workflow_name = WORKFLOW_PATH.rsplit("/", 1)[-1]
    workflow_url = f"{root}/repos/{workflow_repository}/actions/workflows/{workflow_name}/runs"
    dispatch_url = f"{root}/repos/{workflow_repository}/actions/workflows/{workflow_name}/dispatches"
    expected_title = f"Grox sandbox {branch} {project_root} {commit_sha}"
    deadline = monotonic() + timeout_seconds
    dispatch_submitted = False

    if provider_operation_writer is not None:
        # A dispatch is an external side effect. Persist its identity and
        # submission fence before POST; on restart reconcile the exact SHA
        # instead of sending a second workflow_dispatch request.
        provider_identity = {
            "repository": repository,
            "workflow_repository": workflow_repository,
            "workflow_path": WORKFLOW_PATH,
            "workflow_ref": SANDBOX_WORKFLOW_REF,
            "branch": branch,
            "project_root": project_root,
            "commit_sha": commit_sha,
        }
        fingerprint_payload = json.dumps(
            provider_identity, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode("utf-8")
        request_fingerprint = "sha256:" + hashlib.sha256(fingerprint_payload).hexdigest()
        operation_key = f"sandbox_dispatch:{commit_sha}"

        async def reconcile_dispatch():
            # GitHub may accept workflow_dispatch before the run appears in
            # list_workflow_runs. Poll only within a bounded recovery window;
            # never interpret one negative lookup as permission to resubmit.
            reconcile_deadline = min(deadline, monotonic() + 60.0)
            while True:
                runs = []
                page_number = 1
                while True:
                    async with session.get(
                        workflow_url,
                        headers=headers,
                        params={
                            "event": "workflow_dispatch",
                            "per_page": "100",
                            "page": str(page_number),
                        },
                    ) as response:
                        if response.status != 200:
                            raise SandboxGateError(
                                f"GitHub sandbox reconciliation returned HTTP {response.status}"
                            )
                        payload = await response.json()
                    if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
                        raise SandboxGateError("GitHub returned an invalid sandbox reconciliation response")
                    page_runs = payload["workflow_runs"]
                    runs.extend(page_runs)
                    if len(page_runs) < 100:
                        break
                    page_number += 1
                    if page_number > 1000:
                        raise SandboxGateError("GitHub sandbox reconciliation exceeds the safe page limit")

                exact = [
                    run for run in runs
                    if isinstance(run, dict)
                    and run.get("display_title") == expected_title
                    and run.get("event") == "workflow_dispatch"
                    and run.get("head_branch") == SANDBOX_WORKFLOW_REF
                    and run.get("path") in {
                        WORKFLOW_PATH,
                        f"{WORKFLOW_PATH}@refs/heads/{SANDBOX_WORKFLOW_REF}",
                    }
                    and isinstance(run.get("id"), int)
                    and not isinstance(run.get("id"), bool)
                    and run.get("id") > 0
                ]
                if len(exact) > 1:
                    raise SandboxGateError("multiple sandbox runs match the fenced dispatch identity")
                if exact:
                    matched = exact[0]
                    attempt = matched.get("run_attempt")
                    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt <= 0:
                        raise SandboxGateError("reconciled sandbox run has an invalid attempt")
                    return {
                        "run_id": matched["id"],
                        "run_attempt": attempt,
                        "commit_sha": commit_sha,
                        "branch": branch,
                        "project_root": project_root,
                        "workflow_path": WORKFLOW_PATH,
                        "workflow_ref": SANDBOX_WORKFLOW_REF,
                        "reconciled": True,
                    }

                remaining = reconcile_deadline - monotonic()
                if remaining <= 0:
                    return None
                await sleep(min(poll_interval_seconds, remaining))

        async def submit_dispatch():
            dispatch_payload = {
                "ref": SANDBOX_WORKFLOW_REF,
                "inputs": {
                    "project_branch": branch,
                    "project_root": project_root,
                    "project_commit_sha": commit_sha,
                },
            }
            async with session.post(
                dispatch_url, headers=headers, json=dispatch_payload
            ) as response:
                if response.status != 204:
                    raise SandboxGateError(
                        f"GitHub sandbox workflow dispatch returned HTTP {response.status}"
                    )
            return {
                "accepted": True,
                "commit_sha": commit_sha,
                "branch": branch,
                "project_root": project_root,
                "workflow_path": WORKFLOW_PATH,
                "workflow_ref": SANDBOX_WORKFLOW_REF,
            }

        await execute_fenced_provider_operation(
            provider_operation_writer,
            order_id=order_id,
            operation_key=operation_key,
            provider="github",
            operation_kind="workflow_dispatch",
            provider_identity=provider_identity,
            fingerprint_version="sha256-json-v1",
            request_fingerprint=request_fingerprint,
            submit=submit_dispatch,
            reconcile=reconcile_dispatch,
        )
        dispatch_submitted = True

    while True:
        all_runs = []
        page = 1
        while True:
            async with session.get(
                workflow_url,
                headers=headers,
                params={"event": "workflow_dispatch", "per_page": "100", "page": str(page)},
            ) as response:
                if response.status != 200:
                    raise SandboxGateError(
                        f"GitHub sandbox workflow lookup returned HTTP {response.status}"
                    )
                payload = await response.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
                raise SandboxGateError("GitHub returned an invalid sandbox workflow response")
            page_runs = payload["workflow_runs"]
            all_runs.extend(page_runs)
            if len(page_runs) < 100:
                break
            page += 1
            if page > 1000:
                raise SandboxGateError("GitHub sandbox workflow history exceeds the safe page limit")

        matches = [
            run for run in all_runs
            if isinstance(run, dict)
            and run.get("display_title") == expected_title
            and run.get("event") == "workflow_dispatch"
            and run.get("head_branch") == SANDBOX_WORKFLOW_REF
            and run.get("path") in {
                WORKFLOW_PATH,
                f"{WORKFLOW_PATH}@refs/heads/{SANDBOX_WORKFLOW_REF}",
            }
        ]
        if len(matches) > 1:
            raise SandboxGateError("multiple sandbox runs match the same project SHA")

        if not matches and not dispatch_submitted:
            dispatch_payload = {
                "ref": SANDBOX_WORKFLOW_REF,
                "inputs": {
                    "project_branch": branch,
                    "project_root": project_root,
                    "project_commit_sha": commit_sha,
                },
            }
            async with session.post(
                dispatch_url, headers=headers, json=dispatch_payload
            ) as dispatch_response:
                if dispatch_response.status != 204:
                    raise SandboxGateError(
                        f"GitHub sandbox workflow dispatch returned HTTP {dispatch_response.status}"
                    )
            dispatch_submitted = True

        if matches:
            run = matches[0]
            status = run.get("status")
            if status == "completed":
                run_id = run.get("id")
                attempt = run.get("run_attempt")
                if (
                    isinstance(run_id, bool) or not isinstance(run_id, int) or run_id <= 0
                    or isinstance(attempt, bool) or not isinstance(attempt, int) or attempt <= 0
                ):
                    raise SandboxGateError("completed sandbox run has invalid identity")
                if run.get("conclusion") != "success":
                    diagnostics = None
                    try:
                        diagnostics = await fetch_generated_project_sandbox_diagnostics(
                            session, root, headers, repository, commit_sha, run_id, attempt,
                            workflow_repository=workflow_repository,
                        )
                    except Exception as diagnostic_error:
                        print(f"[SANDBOX DIAGNOSTICS UNAVAILABLE] {type(diagnostic_error).__name__}: {diagnostic_error}")
                        diagnostics = None
                    raise SandboxRunFailed(
                        f"the exact sandbox run concluded with {run.get('conclusion')!r}",
                        diagnostics=diagnostics,
                        run_id=run_id,
                        run_attempt=attempt,
                    )
                branch_url = (
                    f"{root}/repos/{repository}/git/ref/heads/{quote(branch, safe='')}"
                )
                async with session.get(branch_url, headers=headers) as branch_response:
                    if branch_response.status != 200:
                        raise SandboxGateError(
                            f"GitHub branch verification returned HTTP {branch_response.status}"
                        )
                    branch_payload = await branch_response.json()
                actual_sha = (
                    branch_payload.get("object", {}).get("sha")
                    if isinstance(branch_payload, dict)
                    and isinstance(branch_payload.get("object"), dict)
                    else None
                )
                if actual_sha != commit_sha:
                    raise SandboxBranchMoved(
                        "generated branch no longer points at the sandbox-tested commit"
                    )
                try:
                    image_evidence = await fetch_generated_project_image_evidence(
                        session, root, headers, repository, branch, commit_sha,
                        run_id, attempt, workflow_repository=workflow_repository,
                    )
                except GeneratedImageEvidenceError as error:
                    raise SandboxGateError(
                        f"trusted sandbox image evidence is unavailable or invalid: {error}"
                    ) from error
                return {
                    "run_id": run_id,
                    "run_attempt": attempt,
                    "commit_sha": commit_sha,
                    "conclusion": "success",
                    **image_evidence,
                }
            if status not in {"queued", "in_progress", "requested", "waiting", "pending"}:
                raise SandboxGateError(f"sandbox run has an unsupported status: {status!r}")

        if monotonic() >= deadline:
            raise SandboxWaitTimeout(
                "the exact generated-project sandbox run did not finish before timeout"
            )
        await sleep(poll_interval_seconds)
