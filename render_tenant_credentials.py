"""Secret-only Render handoff for a tenant-scoped Neon DATABASE_URL.

This module stores one verified tenant URI on one exactly matched Render service.
It never returns, logs, or persists the URI. It deliberately does not trigger a
deploy; the caller must first persist the delivery state and then deploy once.
"""
from __future__ import annotations

import re
from typing import Any, Awaitable, Callable, Mapping
from urllib.parse import parse_qs, quote, unquote, urlsplit

from render_deploy import render_service_matches_request


API_BASE_URL = "https://api.render.com/v1"
MAX_ENV_PAGES = 20


class RenderTenantCredentialError(RuntimeError):
    """Safe-to-display error without credentials or Render response bodies."""


ResponseBody = Mapping[str, Any] | list[Any]
RequestJson = Callable[..., Awaitable[tuple[int, ResponseBody]]]


def _valid_neon_uri(
    uri: str, *, role_name: str, database_name: str, expected_hostname: str
) -> bool:
    if not isinstance(uri, str) or not 1 <= len(uri) <= 8192:
        return False
    try:
        parsed = urlsplit(uri)
        query = parse_qs(parsed.query)
        return (
            parsed.scheme in {"postgres", "postgresql"}
            and bool(parsed.hostname)
            and parsed.hostname == expected_hostname
            and unquote(parsed.username or "") == role_name
            and bool(parsed.password)
            and unquote(parsed.path.lstrip("/")) == database_name
            and query.get("sslmode") == ["require"]
        )
    except (ValueError, UnicodeError):
        return False


async def _read_direct_database_url(
    request_json: RequestJson,
    *,
    service_id: str,
    headers: Mapping[str, str],
) -> str | None:
    cursor: str | None = None
    seen: set[str] = set()
    for _ in range(MAX_ENV_PAGES):
        params: dict[str, Any] = {"limit": 100}
        if cursor:
            params["cursor"] = cursor
        status, body = await request_json(
            "GET",
            f"{API_BASE_URL}/services/{service_id}/env-vars",
            headers=headers,
            params=params,
            payload=None,
        )
        if status != 200:
            raise RenderTenantCredentialError(
                f"Render environment reconciliation failed (HTTP {status})."
            )
        if not isinstance(body, list):
            raise RenderTenantCredentialError(
                "Render environment response is malformed."
            )
        for item in body:
            if not isinstance(item, Mapping) or not isinstance(item.get("envVar"), Mapping):
                raise RenderTenantCredentialError(
                    "Render environment page contains a malformed entry."
                )
            env_var = item["envVar"]
            if not isinstance(env_var.get("key"), str):
                raise RenderTenantCredentialError(
                    "Render environment page contains an invalid key."
                )
            if env_var.get("key") == "DATABASE_URL":
                value = env_var.get("value")
                if not isinstance(value, str):
                    raise RenderTenantCredentialError(
                        "Render returned a malformed DATABASE_URL environment entry."
                    )
                return value
        if not body:
            return None
        next_cursor = body[-1].get("cursor") if isinstance(body[-1], Mapping) else None
        if not isinstance(next_cursor, str) or not next_cursor:
            if len(body) >= 100:
                raise RenderTenantCredentialError(
                    "Render environment page is incomplete; refusing to overwrite an unknown value."
                )
            return None
        if next_cursor in seen:
            raise RenderTenantCredentialError(
                "Render environment pagination repeated without progress."
            )
        seen.add(next_cursor)
        cursor = next_cursor
    raise RenderTenantCredentialError(
        "Render environment listing exceeded the reconciliation page limit."
    )


async def store_tenant_database_url_in_render(
    *,
    api_key: str,
    service_id: str,
    service_name: str,
    owner_id: str,
    repo: str,
    branch: str,
    root_dir: str,
    role_name: str,
    database_name: str,
    expected_hostname: str,
    database_url: str,
    request_json: RequestJson,
    ensure_live_lease: Callable[[], Awaitable[bool]],
) -> bool:
    """Store DATABASE_URL only after verifying the exact service and URI identity.

    The caller must load service_id from the same order's fenced tenant ledger.
    Existing, different DATABASE_URL values are never overwritten automatically.
    On an ambiguous PUT outcome, the function performs read-only reconciliation
    and never sends a second PUT. Deploy triggering is intentionally separate.
    """
    if not isinstance(api_key, str) or not api_key.strip():
        raise ValueError("RENDER_API_KEY is required.")
    if not isinstance(service_id, str) or not re.fullmatch(r"srv-[A-Za-z0-9-]{8,80}", service_id):
        raise ValueError("Render service ID is invalid.")
    if not isinstance(owner_id, str) or not owner_id.strip():
        raise ValueError("Render owner ID is required.")
    if not isinstance(service_name, str) or not service_name.strip():
        raise ValueError("Render service name is required.")
    if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError("GitHub repository identity is invalid.")
    if not isinstance(branch, str) or not branch.strip() or branch.startswith("-"):
        raise ValueError("Git branch identity is invalid.")
    if not isinstance(root_dir, str) or not root_dir.strip():
        raise ValueError("Render root directory is required.")
    if not isinstance(role_name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", role_name):
        raise ValueError("Tenant database role name is invalid.")
    if not isinstance(database_name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", database_name):
        raise ValueError("Tenant database name is invalid.")
    if (
        not isinstance(expected_hostname, str)
        or not re.fullmatch(r"ep-[a-z0-9-]+(?:-pooler)?\.[a-z0-9-]+\.aws\.neon\.tech", expected_hostname)
    ):
        raise ValueError("Expected Neon endpoint hostname is invalid.")
    if not callable(request_json):
        raise TypeError("request_json must be callable.")
    if not callable(ensure_live_lease):
        raise TypeError("ensure_live_lease must be callable.")
    if not _valid_neon_uri(database_url, role_name=role_name, database_name=database_name, expected_hostname=expected_hostname):
        raise ValueError("DATABASE_URL does not match the expected Neon tenant identity.")

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    service_url = f"{API_BASE_URL}/services/{quote(service_id, safe='')}"
    try:
        status, service_body = await request_json(
            "GET", service_url, headers=headers, params={}, payload=None
        )
        if status != 200:
            raise RenderTenantCredentialError(
                f"Render service identity lookup failed (HTTP {status})."
            )
        service = service_body.get("service", service_body) if isinstance(service_body, Mapping) else None
        if not isinstance(service, Mapping) or service.get("id") != service_id:
            raise RenderTenantCredentialError(
                "Render returned a service with an unexpected ID."
            )
        if not render_service_matches_request(
            service,
            service_name=service_name,
            owner_id=owner_id,
            repo=repo,
            branch=branch,
            root_dir=root_dir,
        ):
            raise RenderTenantCredentialError(
                "Render service identity does not match the tenant's recorded deployment."
            )

        existing = await _read_direct_database_url(
            request_json, service_id=service_id, headers=headers
        )
        if existing == database_url:
            if await ensure_live_lease() is not True:
                raise RenderTenantCredentialError(
                    "Tenant credential lease was lost while reconciling the existing Render secret."
                )
            return True
        if existing is not None:
            raise RenderTenantCredentialError(
                "Render service already has a different DATABASE_URL; manual reconciliation is required."
            )

        # Service identity and env listing may take several network round trips.
        # Re-fence immediately before the credential mutation, not merely before
        # entering this handoff from the provisioning worker.
        if await ensure_live_lease() is not True:
            raise RenderTenantCredentialError(
                "Tenant credential lease was lost before Render secret delivery."
            )

        env_url = f"{API_BASE_URL}/services/{quote(service_id, safe='')}/env-vars/DATABASE_URL"
        try:
            update_status, _ = await request_json(
                "PUT",
                env_url,
                headers=headers,
                params={},
                payload={"value": database_url},
            )
        except Exception:
            update_status = None

        if update_status == 200:
            # A successful HTTP status is not proof that the intended secret
            # is stored. Read it back and require an exact value match.
            try:
                reconciled = await _read_direct_database_url(
                    request_json, service_id=service_id, headers=headers
                )
            except Exception:
                reconciled = None
            if reconciled != database_url:
                raise RenderTenantCredentialError(
                    "Render accepted the credential update but read-back did not confirm the exact value; manual reconciliation is required."
                )
            # Re-fence after read-back before reporting a successful handoff.
            if await ensure_live_lease() is not True:
                raise RenderTenantCredentialError(
                    "Tenant credential lease was lost after Render secret delivery; reconcile before continuing."
                )
            return True

        # PUT is idempotent, but do not blindly repeat it after an uncertain
        # response. Read the direct env var and accept only an exact match.
        if update_status is None or update_status in {408, 409, 423, 429} or update_status >= 500:
            try:
                reconciled = await _read_direct_database_url(
                    request_json, service_id=service_id, headers=headers
                )
            except Exception:
                reconciled = None
            if reconciled == database_url:
                if await ensure_live_lease() is not True:
                    raise RenderTenantCredentialError(
                        "Tenant credential lease was lost while reconciling the Render secret update."
                    )
                return True
            raise RenderTenantCredentialError(
                "Render credential update outcome is unresolved; no second update was sent."
            )

        raise RenderTenantCredentialError(
            f"Render credential update was rejected (HTTP {update_status})."
        )
    except RenderTenantCredentialError:
        raise
    except Exception:
        raise RenderTenantCredentialError(
            "Render tenant credential delivery failed; secret values were not returned."
        ) from None
