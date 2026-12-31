"""Single-attempt Render deploy trigger and bounded post-deploy verification.

This module is deliberately callback-driven: the caller must durably record a
one-time deploy intent before the POST and persist the returned deploy ID before
polling. Ambiguous POST outcomes are reconciled with read-only GET requests;
they are never retried automatically.
"""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping
from urllib.parse import quote

API_BASE_URL = "https://api.render.com/v1"
RequestJson = Callable[..., Awaitable[tuple[int, Any]]]
PersistDeployId = Callable[..., Awaitable[bool]]
HealthCheck = Callable[..., Awaitable[bool]]


class RenderTenantDeployError(RuntimeError):
    """Safe deploy error; never includes response bodies or credentials."""


class RenderTenantDeployReconciliationRequired(RenderTenantDeployError):
    """A deploy POST may have succeeded but cannot be proven from read-only state."""


def _service_id(value: str) -> bool:
    return isinstance(value, str) and re.fullmatch(r"srv-[A-Za-z0-9-]{8,80}", value) is not None


def _commit_id(value: str) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{40}", value) is not None


def _deploy_object(value: Any) -> Mapping[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    item = value.get("deploy", value)
    return item if isinstance(item, Mapping) else None


async def _reconcile_deploy(
    request_json: RequestJson, *, service_id: str, headers: Mapping[str, str],
    commit_id: str, created_after: str,
) -> Mapping[str, Any] | None:
    status, body = await request_json(
        "GET",
        f"{API_BASE_URL}/services/{quote(service_id, safe='')}/deploys",
        headers=headers,
        params={"createdAfter": created_after, "limit": 20},
        payload=None,
    )
    if status != 200 or not isinstance(body, list):
        return None
    matches = []
    for row in body:
        deploy = _deploy_object(row)
        if not deploy:
            continue
        commit = deploy.get("commit")
        deploy_commit = commit.get("id") if isinstance(commit, Mapping) else None
        if deploy_commit == commit_id and deploy.get("trigger") == "api":
            matches.append(deploy)
    # Multiple matches are ambiguous; never select an arbitrary deployment.
    return matches[0] if len(matches) == 1 else None


def _utc_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


async def reconcile_tenant_deploy(
    *,
    api_key: str,
    service_id: str,
    commit_id: str,
    intent_at: datetime | str,
    request_json: RequestJson,
    persist_deploy_id: PersistDeployId,
    page_limit: int = 100,
    max_pages: int = 3,
) -> str:
    """Recover a deploy after a worker crash using read-only, paginated API calls."""
    if not isinstance(api_key, str) or not api_key.strip():
        raise ValueError("RENDER_API_KEY is required.")
    if not _service_id(service_id) or not _commit_id(commit_id):
        raise ValueError("Render service ID or Git commit SHA is invalid.")
    if not callable(request_json) or not callable(persist_deploy_id):
        raise TypeError("Render reconciliation callbacks must be callable.")
    intent_time = _utc_datetime(intent_at)
    if intent_time is None:
        raise RenderTenantDeployReconciliationRequired(
            "Persisted deploy intent timestamp is missing or invalid."
        )
    if isinstance(page_limit, bool) or page_limit != 100:
        raise ValueError("Render reconciliation page size must be 100.")
    if isinstance(max_pages, bool) or not isinstance(max_pages, int) or not 1 <= max_pages <= 3:
        raise ValueError("Render reconciliation page bound must be between 1 and 3.")

    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    url = f"{API_BASE_URL}/services/{quote(service_id, safe='')}/deploys"
    created_after = intent_time.isoformat(timespec="microseconds").replace("+00:00", "Z")
    cursor = None
    seen_cursors: set[str] = set()
    matches: dict[str, Mapping[str, Any]] = {}

    for page_number in range(max_pages):
        params: dict[str, Any] = {"createdAfter": created_after, "limit": page_limit}
        if cursor is not None:
            params["cursor"] = cursor
        try:
            status, body = await request_json(
                "GET", url, headers=headers, params=params, payload=None
            )
        except Exception:
            raise RenderTenantDeployReconciliationRequired(
                "Render deploy list could not be read safely."
            ) from None
        if status != 200 or not isinstance(body, list) or len(body) > page_limit:
            raise RenderTenantDeployReconciliationRequired(
                "Render deploy list returned an invalid response."
            )

        page_cursors: set[str] = set()
        for row in body:
            if not isinstance(row, Mapping):
                raise RenderTenantDeployReconciliationRequired(
                    "Render deploy list contains a malformed row."
                )
            row_cursor = row.get("cursor")
            deploy = row.get("deploy")
            if (
                not isinstance(row_cursor, str)
                or not row_cursor
                or row_cursor in page_cursors
                or not isinstance(deploy, Mapping)
            ):
                raise RenderTenantDeployReconciliationRequired(
                    "Render deploy list contains an invalid deploy or cursor."
                )
            page_cursors.add(row_cursor)
            commit = deploy.get("commit")
            deploy_commit_id = commit.get("id") if isinstance(commit, Mapping) else None
            if deploy_commit_id != commit_id or deploy.get("trigger") != "api":
                continue
            created_at = _utc_datetime(deploy.get("createdAt"))
            deploy_id = deploy.get("id")
            if (
                created_at is None
                or created_at < intent_time
                or not isinstance(deploy_id, str)
                or re.fullmatch(r"dep-[A-Za-z0-9-]{8,100}", deploy_id) is None
            ):
                continue
            matches[deploy_id] = deploy
            if len(matches) > 1:
                raise RenderTenantDeployReconciliationRequired(
                    "Multiple Render deploys match the persisted intent; manual reconciliation is required."
                )

        if len(body) < page_limit:
            break
        next_cursor = body[-1].get("cursor") if body else None
        if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
            raise RenderTenantDeployReconciliationRequired(
                "Render deploy pagination cursor is missing or repeated."
            )
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    else:
        raise RenderTenantDeployReconciliationRequired(
            "Render deploy reconciliation reached its page limit without proving the full result set."
        )

    if len(matches) != 1:
        raise RenderTenantDeployReconciliationRequired(
            "No unique Render deploy matches the persisted intent; no new deploy was sent."
        )
    deploy_id = next(iter(matches))
    if await persist_deploy_id(
        deploy_id=deploy_id, service_id=service_id, commit_id=commit_id
    ) is not True:
        raise RenderTenantDeployReconciliationRequired(
            "Recovered Render deploy identity could not be durably persisted."
        )
    return deploy_id


async def trigger_tenant_deploy(
    *,
    api_key: str,
    service_id: str,
    commit_id: str,
    request_json: RequestJson,
    record_deploy_intent: Callable[[], Awaitable[bool]],
    persist_deploy_id: PersistDeployId,
    now: Callable[[], datetime] | None = None,
) -> str:
    """Record intent, trigger exactly one deploy, reconcile uncertainty, persist ID."""
    if not isinstance(api_key, str) or not api_key.strip():
        raise ValueError("RENDER_API_KEY is required.")
    if not _service_id(service_id):
        raise ValueError("Render service ID is invalid.")
    if not _commit_id(commit_id):
        raise ValueError("Git commit SHA must be a full 40-character hash.")
    if not callable(request_json) or not callable(record_deploy_intent) or not callable(persist_deploy_id):
        raise TypeError("Render deploy callbacks must be callable.")

    if await record_deploy_intent() is not True:
        raise RenderTenantDeployReconciliationRequired(
            "Durable deploy intent was not recorded; no deploy request was sent."
        )

    timestamp = (now or (lambda: datetime.now(timezone.utc)))()
    if timestamp.tzinfo is None:
        raise ValueError("Deploy reconciliation timestamp must be timezone-aware.")
    created_after = timestamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    url = f"{API_BASE_URL}/services/{quote(service_id, safe='')}/deploys"
    deploy = None
    try:
        status, body = await request_json(
            "POST", url, headers=headers, params={},
            payload={"commitId": commit_id, "clearCache": "do_not_clear"},
        )
        deploy = _deploy_object(body)
        if status not in {200, 201, 202} or not deploy:
            if status not in {408, 409, 423, 429, 500, 502, 503, 504} and not (status and status >= 500):
                raise RenderTenantDeployError(f"Render rejected deploy request (HTTP {status}).")
            deploy = None
    except RenderTenantDeployError:
        raise
    except Exception:
        deploy = None

    if deploy is None:
        try:
            deploy = await _reconcile_deploy(
                request_json, service_id=service_id, headers=headers,
                commit_id=commit_id, created_after=created_after,
            )
        except Exception:
            deploy = None
    if deploy is None:
        raise RenderTenantDeployReconciliationRequired(
            "Deploy outcome is unresolved; no second deploy request was sent."
        )

    deploy_id = deploy.get("id")
    deploy_commit = deploy.get("commit")
    deploy_commit_id = deploy_commit.get("id") if isinstance(deploy_commit, Mapping) else None
    if (
        not isinstance(deploy_id, str)
        or not re.fullmatch(r"dep-[A-Za-z0-9-]{8,100}", deploy_id)
        or deploy_commit_id != commit_id
    ):
        raise RenderTenantDeployReconciliationRequired(
            "Render deploy identity could not be verified; manual reconciliation is required."
        )
    if await persist_deploy_id(deploy_id=deploy_id, service_id=service_id, commit_id=commit_id) is not True:
        raise RenderTenantDeployReconciliationRequired(
            "Render deploy ID could not be durably recorded; manual reconciliation is required."
        )
    return deploy_id


async def wait_for_tenant_deploy(
    *,
    api_key: str,
    service_id: str,
    deploy_id: str,
    request_json: RequestJson,
    health_check: HealthCheck,
    health_path: str = "/health",
    expected_bot_id: str | int | None = None,
    timeout_seconds: float = 900,
    poll_interval_seconds: float = 5,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    monotonic: Callable[[], float] | None = None,
) -> str:
    """Wait for Render's terminal deploy state, then verify the exact health URL."""
    import time

    if not isinstance(api_key, str) or not api_key.strip():
        raise ValueError("RENDER_API_KEY is required.")
    if not _service_id(service_id):
        raise ValueError("Render service ID is invalid.")
    if not isinstance(deploy_id, str) or not re.fullmatch(r"dep-[A-Za-z0-9-]{8,100}", deploy_id):
        raise ValueError("Render deploy ID is invalid.")
    if health_path != "/health":
        raise ValueError("Tenant health path must be /health.")
    if expected_bot_id is not None and (
        isinstance(expected_bot_id, bool)
        or not str(expected_bot_id).isdigit()
        or not 17 <= len(str(expected_bot_id)) <= 20
    ):
        raise ValueError("Expected Discord bot ID is invalid.")
    if not callable(request_json) or not callable(health_check) or not callable(sleep):
        raise TypeError("Deploy polling callbacks must be callable.")
    if not isinstance(timeout_seconds, (int, float)) or not 1 <= timeout_seconds <= 1800:
        raise ValueError("Deploy timeout must be between 1 and 1800 seconds.")
    if not isinstance(poll_interval_seconds, (int, float)) or not 0.1 <= poll_interval_seconds <= 60:
        raise ValueError("Deploy poll interval must be between 0.1 and 60 seconds.")

    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    service_url = f"{API_BASE_URL}/services/{quote(service_id, safe='')}"
    service_status, service_body = await request_json(
        "GET", service_url, headers=headers, params={}, payload=None
    )
    service = service_body.get("service", service_body) if isinstance(service_body, Mapping) else None
    if service_status != 200 or not isinstance(service, Mapping) or service.get("id") != service_id:
        raise RenderTenantDeployReconciliationRequired(
            "Render service identity could not be verified before health checking."
        )
    details = service.get("serviceDetails")
    service_public_url = service.get("url") or (
        details.get("url") if isinstance(details, Mapping) else None
    )
    if (
        not isinstance(service_public_url, str)
        or not re.fullmatch(r"https://[A-Za-z0-9-]+\.onrender\.com/?", service_public_url)
    ):
        raise RenderTenantDeployReconciliationRequired(
            "Render service did not return a verified onrender.com URL."
        )
    health_url = service_public_url.rstrip("/") + health_path
    url = (
        f"{API_BASE_URL}/services/{quote(service_id, safe='')}/deploys/"
        f"{quote(deploy_id, safe='')}"
    )
    clock = monotonic or time.monotonic
    deadline = clock() + timeout_seconds
    while clock() < deadline:
        status, body = await request_json("GET", url, headers=headers, params={}, payload=None)
        deploy = _deploy_object(body)
        if status != 200 or not deploy or deploy.get("id") != deploy_id:
            raise RenderTenantDeployReconciliationRequired(
                "Render deploy status could not be verified."
            )
        state = deploy.get("status")
        if state in {"build_failed", "update_failed", "canceled", "pre_deploy_failed"}:
            raise RenderTenantDeployError(f"Render deploy finished unsuccessfully ({state}).")
        if state == "live":
            try:
                if expected_bot_id is None:
                    healthy = await health_check(health_url)
                else:
                    healthy = await health_check(
                        health_url, expected_bot_id=expected_bot_id
                    )
            except Exception:
                healthy = False
            if healthy is True:
                return "live"
            raise RenderTenantDeployReconciliationRequired(
                "Render deploy is live but tenant /health verification failed."
            )
        if state not in {
            "created", "queued", "build_in_progress", "update_in_progress",
            "pre_deploy_in_progress",
        }:
            raise RenderTenantDeployReconciliationRequired(
                "Render returned an unknown deploy state; manual reconciliation is required."
            )
        await sleep(min(poll_interval_seconds, max(0, deadline - clock())))
    raise RenderTenantDeployReconciliationRequired(
        "Render deploy did not reach a verified terminal state before timeout."
    )
