"""Safe hand-off to the isolated GitHub Actions self-test runner.

This module only dispatches and observes a trusted workflow. Generated Python
is never imported or executed in the Grox process.
"""
import asyncio
import re
from urllib.parse import quote

from github_atomic_publish import generated_project_branch


_EVENT_TYPE = "grox_sandbox_self_test"
_WORKFLOW_NAME = "Grox sandbox self-test"
_WORKFLOW_PATH = ".github/workflows/grox-sandbox-self-test.yml"
_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_PROJECT_PATH_RE = re.compile(
    r"generated_projects/order_[1-9][0-9]{0,17}_[a-f0-9]{6}"
)
_COMMIT_RE = re.compile(r"[a-f0-9]{40}")
_REQUEST_ID_RE = re.compile(r"[a-f0-9]{32}")


def validate_sandbox_reference(
    repo: str,
    project_branch: str,
    project_path: str,
    project_commit: str,
    request_id: str,
) -> None:
    """Fail closed unless every identifier matches Grox's generated-project shape."""
    if (
        not isinstance(repo, str)
        or not _REPO_RE.fullmatch(repo)
        or repo.lower().endswith(".git")
    ):
        raise ValueError("Invalid repository for sandbox self-test.")
    if not isinstance(project_path, str) or not _PROJECT_PATH_RE.fullmatch(project_path):
        raise ValueError("Invalid generated project path for sandbox self-test.")
    if not isinstance(project_branch, str) or "/" not in project_branch:
        raise ValueError("Invalid generated project branch for sandbox self-test.")
    prefix = project_branch.rsplit("/", 1)[0]
    if generated_project_branch(project_path, prefix) != project_branch:
        raise ValueError("Project branch does not match the generated project path.")
    if not isinstance(project_commit, str) or not _COMMIT_RE.fullmatch(project_commit):
        raise ValueError("Invalid generated project commit for sandbox self-test.")
    if not isinstance(request_id, str) or not _REQUEST_ID_RE.fullmatch(request_id):
        raise ValueError("Invalid sandbox self-test request ID.")


async def _response_json(response) -> dict:
    try:
        payload = await response.json()
    except Exception as error:
        raise RuntimeError("GitHub returned an unreadable sandbox status response.") from error
    if not isinstance(payload, dict):
        raise RuntimeError("GitHub returned an invalid sandbox status response.")
    return payload


async def run_generated_project_self_test(
    session,
    api_url: str,
    headers: dict[str, str],
    repo: str,
    project_branch: str,
    project_path: str,
    project_commit: str,
    request_id: str,
    *,
    dispatch: bool = True,
    timeout_seconds: float = 360,
    poll_interval: float = 5,
    sleep=asyncio.sleep,
    monotonic=None,
) -> dict:
    """Optionally dispatch, then observe only the exact request's workflow run.

    Set dispatch=False when recovering a persisted request ID after a process
    interruption. In that mode this function is strictly read-only against
    GitHub Actions and can never create a duplicate workflow run.
    """
    validate_sandbox_reference(
        repo, project_branch, project_path, project_commit, request_id
    )
    if not isinstance(api_url, str) or not api_url.startswith("https://"):
        raise ValueError("Sandbox self-test requires the HTTPS GitHub API.")
    if timeout_seconds <= 0 or poll_interval <= 0:
        raise ValueError("Sandbox self-test timing values must be positive.")

    import time
    clock = monotonic or time.monotonic
    repository = quote(repo, safe="/")
    dispatch_url = f"{api_url.rstrip('/')}/repos/{repository}/dispatches"
    runs_url = (
        f"{api_url.rstrip('/')}/repos/{repository}/actions/runs"
        "?event=repository_dispatch&branch=main&per_page=100"
    )
    max_run_pages = 20
    expected_title = f"{_WORKFLOW_NAME} {request_id}"

    if dispatch:
        async with session.post(
            dispatch_url,
            headers=headers,
            json={
                "event_type": _EVENT_TYPE,
                "client_payload": {
                    "project_branch": project_branch,
                    "project_path": project_path,
                    "project_commit": project_commit,
                    "request_id": request_id,
                },
            },
        ) as response:
            if response.status != 204:
                if response.status in (401, 403):
                    detail = "GITHUB_TOKEN needs Contents: write permission for repository_dispatch."
                else:
                    detail = f"HTTP {response.status}"
                raise RuntimeError(
                    "GitHub rejected the sandbox self-test dispatch; " + detail
                )

    deadline = clock() + timeout_seconds
    observed_run_id = None
    while clock() < deadline:
        if observed_run_id is not None:
            # Once the complete paginated scan has established a unique run,
            # poll that run directly instead of rescanning up to 2,000 entries
            # every few seconds while the container is still executing.
            run_url = f"{api_url.rstrip('/')}/repos/{repository}/actions/runs/{observed_run_id}"
            async with session.get(run_url, headers=headers) as response:
                if response.status != 200:
                    if response.status in (401, 403):
                        detail = "GITHUB_TOKEN needs Actions: read permission to inspect workflow runs."
                    else:
                        detail = f"HTTP {response.status}"
                    raise RuntimeError("GitHub sandbox status lookup failed; " + detail)
                matching = await _response_json(response)
            polled_run_id = matching.get("id")
            if (
                not isinstance(polled_run_id, int)
                or isinstance(polled_run_id, bool)
                or polled_run_id != observed_run_id
                or matching.get("event") != "repository_dispatch"
                or matching.get("name") != _WORKFLOW_NAME
                or matching.get("path") != _WORKFLOW_PATH
                or matching.get("display_title") != expected_title
                or matching.get("head_branch") != "main"
            ):
                raise ValueError(
                    "GitHub sandbox run identity changed during status polling; "
                    "manual review is required."
                )
            if matching.get("status") == "completed":
                return {
                    "success": matching.get("conclusion") == "success",
                    "conclusion": matching.get("conclusion"),
                    "run_id": observed_run_id,
                    "run_url": matching.get("html_url"),
                }
        else:
            matches = []
            for page in range(1, max_run_pages + 1):
                page_url = f"{runs_url}&page={page}"
                async with session.get(page_url, headers=headers) as response:
                    if response.status != 200:
                        if response.status in (401, 403):
                            detail = "GITHUB_TOKEN needs Actions: read permission to inspect workflow runs."
                        else:
                            detail = f"HTTP {response.status}"
                        raise RuntimeError("GitHub sandbox status lookup failed; " + detail)
                    payload = await _response_json(response)

                runs = payload.get("workflow_runs")
                if not isinstance(runs, list):
                    raise RuntimeError("GitHub sandbox status response omitted workflow_runs.")

                matches.extend(
                    run for run in runs
                    if isinstance(run, dict)
                    and run.get("event") == "repository_dispatch"
                    and run.get("name") == _WORKFLOW_NAME
                    and run.get("path") == _WORKFLOW_PATH
                    and run.get("display_title") == expected_title
                    and run.get("head_branch") == "main"
                )
                if len(matches) > 1:
                    raise ValueError(
                        "Multiple GitHub sandbox runs match the same persisted request ID; "
                        "manual review is required."
                    )
                # Inspect every page before accepting a match so a duplicate
                # request ID on a later page cannot be silently ignored.
                if len(runs) < 100:
                    break
            else:
                raise ValueError(
                    "GitHub sandbox run lookup reached its 20-page safety limit; "
                    "manual review is required because the run identity is unresolved."
                )

            matching = matches[0] if matches else None
            if matching is not None:
                run_id = matching.get("id")
                if not isinstance(run_id, int) or isinstance(run_id, bool) or run_id <= 0:
                    raise ValueError(
                        "GitHub sandbox run response omitted a valid run ID; "
                        "manual review is required."
                    )
                observed_run_id = run_id
                if matching.get("status") == "completed":
                    return {
                        "success": matching.get("conclusion") == "success",
                        "conclusion": matching.get("conclusion"),
                        "run_id": observed_run_id,
                        "run_url": matching.get("html_url"),
                    }

        remaining = deadline - clock()
        if remaining > 0:
            await sleep(min(poll_interval, remaining))

    raise TimeoutError("GitHub sandbox self-test did not finish before its deadline.")
