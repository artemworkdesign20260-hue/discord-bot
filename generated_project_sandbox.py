"""Fail-closed polling for the trusted generated-project sandbox workflow."""
from __future__ import annotations

import asyncio
import time
from urllib.parse import quote

from generated_project_image import (
    GeneratedImageEvidenceError,
    fetch_generated_project_image_evidence,
)


WORKFLOW_PATH = ".github/workflows/generated-project-sandbox.yml"


class SandboxGateError(RuntimeError):
    """The sandbox result cannot safely authorize a Render deployment."""


class SandboxRunFailed(SandboxGateError):
    """The exact sandbox run completed without success."""


class SandboxWaitTimeout(SandboxGateError):
    """The exact sandbox run has not completed before the bounded deadline."""


class SandboxBranchMoved(SandboxGateError):
    """The generated branch no longer points at the tested commit."""


async def wait_for_generated_project_sandbox(
    session,
    api_url: str,
    headers: dict[str, str],
    repository: str,
    branch: str,
    commit_sha: str,
    *,
    timeout_seconds: float = 900,
    poll_interval_seconds: float = 15,
    sleep=asyncio.sleep,
    monotonic=time.monotonic,
) -> dict:
    """Wait for exactly one successful trusted sandbox run for this project SHA.

    The workflow endpoint scopes results to the trusted workflow file. Matching
    by its exact run title prevents a different order or commit from satisfying
    this gate. A final branch-ref read rejects a commit that moved after the
    sandbox completed. All unknown, duplicate, failed, and timed-out outcomes
    fail closed.
    """
    import re

    if not isinstance(repository, str) or not re.fullmatch(
        r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository
    ):
        raise ValueError("repository must be owner/name")
    if not isinstance(branch, str) or not re.fullmatch(
        r"generated-projects/order_[0-9]+_[0-9a-f]{6}", branch
    ):
        raise ValueError("branch is not a valid generated-project branch")
    if not isinstance(commit_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
        raise ValueError("commit_sha must be a lowercase 40-character SHA")
    for name, value in (
        ("timeout_seconds", timeout_seconds),
        ("poll_interval_seconds", poll_interval_seconds),
    ):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ValueError(f"{name} must be a positive number")

    root = api_url.rstrip("/")
    workflow_url = (
        f"{root}/repos/{repository}/actions/workflows/"
        f"{WORKFLOW_PATH.rsplit('/', 1)[-1]}/runs"
    )
    expected_title = f"Grox sandbox {commit_sha}"
    deadline = monotonic() + timeout_seconds

    while True:
        all_runs = []
        page = 1
        while True:
            async with session.get(
                workflow_url,
                headers=headers,
                params={
                    "event": "workflow_run",
                    "per_page": "100",
                    "page": str(page),
                },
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
            and run.get("event") == "workflow_run"
            and run.get("path") == f"{WORKFLOW_PATH}@main"
        ]
        if len(matches) > 1:
            raise SandboxGateError("multiple sandbox runs match the same project SHA")

        if matches:
            run = matches[0]
            status = run.get("status")
            if status == "completed":
                if run.get("conclusion") != "success":
                    raise SandboxRunFailed(
                        f"the exact sandbox run concluded with {run.get('conclusion')!r}"
                    )
                run_id = run.get("id")
                attempt = run.get("run_attempt")
                if (
                    isinstance(run_id, bool) or not isinstance(run_id, int) or run_id <= 0
                    or isinstance(attempt, bool) or not isinstance(attempt, int) or attempt <= 0
                ):
                    raise SandboxGateError("successful sandbox run has invalid identity")
                branch_url = (
                    f"{root}/repos/{repository}/git/ref/heads/"
                    f"{quote(branch, safe='')}"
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
                        session,
                        root,
                        headers,
                        repository,
                        branch,
                        commit_sha,
                        run_id,
                        attempt,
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
                raise SandboxGateError(
                    f"sandbox run has an unsupported status: {status!r}"
                )

        if monotonic() >= deadline:
            raise SandboxWaitTimeout(
                "the exact generated-project sandbox run did not finish before timeout"
            )
        await sleep(poll_interval_seconds)
