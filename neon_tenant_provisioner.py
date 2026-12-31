"""Safe, reconciliation-first Neon project provisioning primitives.

This module deliberately stops at project metadata. It never returns, logs, or
persists connection URIs or passwords, and it never retries a non-idempotent
project-creation POST after an ambiguous outcome.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping


API_BASE_URL = "https://console.neon.tech/api/v2"
PROJECT_PAGE_SIZE = 100
MAX_PROJECT_PAGES = 20
FREE_PILOT_QUOTAS = {
    "active_time_seconds": 360_000,
    "logical_size_bytes": 1_073_741_824,
    "data_transfer_bytes": 5_368_709_120,
}


class NeonProvisioningError(RuntimeError):
    """A safe-to-display provisioning error without provider response secrets."""


class NeonProvisioningReconciliationRequired(NeonProvisioningError):
    """A create outcome is uncertain; reconcile before any further POST."""


class NeonProvisioningIdentityError(NeonProvisioningError):
    """A resource with the expected name does not match the requested tenant."""


@dataclass(frozen=True)
class NeonTenantProject:
    project_id: str
    project_name: str
    org_id: str
    region_id: str
    branch_id: str | None
    operation_ids: tuple[str, ...]
    created: bool


RequestJson = Callable[..., Awaitable[tuple[int, Mapping[str, Any]]]]


def derive_tenant_project_name(order_id: int, tenant_key_secret: str) -> str:
    """Return a stable, opaque resource name for one immutable Grox order."""
    if isinstance(order_id, bool) or not isinstance(order_id, int) or order_id <= 0:
        raise ValueError("order_id must be a positive integer.")
    if not isinstance(tenant_key_secret, str) or len(tenant_key_secret) < 32:
        raise ValueError("NEON_TENANT_KEY_SECRET must contain at least 32 characters.")
    digest = hmac.new(
        tenant_key_secret.encode("utf-8"),
        str(order_id).encode("ascii"),
        hashlib.sha256,
    ).hexdigest()[:12]
    return f"grox-order-{order_id}-{digest}"

def validate_tenant_project_name(order_id: int, project_name: str) -> str:
    """Validate the immutable project name previously persisted in the order ledger."""
    if isinstance(order_id, bool) or not isinstance(order_id, int) or order_id <= 0:
        raise ValueError("order_id must be a positive integer.")
    expected = rf"grox-order-{order_id}-[0-9a-f]{{12}}"
    if not isinstance(project_name, str) or not re.fullmatch(expected, project_name):
        raise ValueError("Persisted tenant project name does not match the order identity.")
    return project_name


class NeonTenantProjectProvisioner:
    """Create or reconcile a single tenant project without blind POST retries."""

    def __init__(
        self,
        *,
        api_key: str,
        org_id: str,
        region_id: str,
        request_json: RequestJson,
        pg_version: int = 18,
    ) -> None:
        if not isinstance(api_key, str) or not api_key.strip():
            raise ValueError("NEON_API_KEY is required.")
        if not isinstance(org_id, str) or not re.fullmatch(r"[a-z0-9-]{1,60}", org_id):
            raise ValueError("NEON_ORG_ID is invalid.")
        if not isinstance(region_id, str) or not re.fullmatch(r"[a-z0-9-]{1,64}", region_id):
            raise ValueError("NEON_REGION_ID is invalid.")
        if isinstance(pg_version, bool) or not isinstance(pg_version, int) or not 14 <= pg_version <= 18:
            raise ValueError("Unsupported PostgreSQL version.")
        if not callable(request_json):
            raise TypeError("request_json must be an async callable.")
        self._api_key = api_key
        self.org_id = org_id
        self.region_id = region_id
        self.pg_version = pg_version
        self._request_json = request_json

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> tuple[int, Mapping[str, Any]]:
        try:
            status, body = await self._request_json(
                method,
                f"{API_BASE_URL}{path}",
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
                params=dict(params or {}),
                payload=dict(payload) if payload is not None else None,
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # Do not include provider exception text: it can contain request data.
            raise NeonProvisioningReconciliationRequired(
                "Neon API request outcome is unknown; reconcile the exact tenant project before retrying."
            ) from None
        if not isinstance(status, int) or not isinstance(body, Mapping):
            raise NeonProvisioningError("Neon API returned an invalid response.")
        return status, body

    async def _list_matching_projects(self, project_name: str) -> list[Mapping[str, Any]]:
        cursor: str | None = None
        matches: list[Mapping[str, Any]] = []
        seen_cursors: set[str] = set()

        for _ in range(MAX_PROJECT_PAGES):
            params: dict[str, Any] = {"limit": PROJECT_PAGE_SIZE, "org_id": self.org_id}
            if cursor:
                params["cursor"] = cursor
            status, body = await self._request("GET", "/projects", params=params)
            if status != 200:
                raise NeonProvisioningError(
                    f"Neon project reconciliation failed (HTTP {status})."
                )
            projects = body.get("projects")
            if not isinstance(projects, list):
                raise NeonProvisioningError("Neon project list response is malformed.")
            for project in projects:
                if isinstance(project, Mapping) and project.get("name") == project_name:
                    matches.append(project)
            if not projects:
                return matches
            if len(projects) < PROJECT_PAGE_SIZE:
                return matches
            pagination = body.get("pagination")
            next_cursor = pagination.get("cursor") if isinstance(pagination, Mapping) else None
            if not isinstance(next_cursor, str) or not next_cursor:
                raise NeonProvisioningError(
                    "Neon project listing was incomplete; refusing to create a possibly duplicate project."
                )
            if next_cursor in seen_cursors:
                raise NeonProvisioningError(
                    "Neon project pagination repeated without progress; refusing to create a possibly duplicate project."
                )
            seen_cursors.add(next_cursor)
            cursor = next_cursor

        raise NeonProvisioningError(
            "Neon project listing exceeded the reconciliation page limit."
        )

    def _normalize_project(
        self,
        project: Mapping[str, Any],
        *,
        expected_name: str,
        created: bool,
        operations: Any = None,
        branch_info: Any = None,
    ) -> NeonTenantProject:
        project_id = project.get("id")
        actual_name = project.get("name")
        actual_org_id = project.get("org_id")
        actual_region_id = project.get("region_id")
        if (
            not isinstance(project_id, str)
            or not re.fullmatch(r"[a-z0-9-]{1,60}", project_id)
            or actual_name != expected_name
            or actual_org_id != self.org_id
            or actual_region_id != self.region_id
        ):
            raise NeonProvisioningIdentityError(
                "Neon project identity does not match the requested tenant, organization, or region."
            )
        branch = branch_info if isinstance(branch_info, Mapping) else project.get("branch")
        branch_id = branch.get("id") if isinstance(branch, Mapping) else None
        operation_ids: list[str] = []
        if isinstance(operations, list):
            for operation in operations:
                if isinstance(operation, Mapping):
                    operation_id = operation.get("id")
                    if isinstance(operation_id, str) and operation_id:
                        operation_ids.append(operation_id)
        return NeonTenantProject(
            project_id=project_id,
            project_name=actual_name,
            org_id=actual_org_id,
            region_id=actual_region_id,
            branch_id=branch_id if isinstance(branch_id, str) else None,
            operation_ids=tuple(operation_ids),
            created=created,
        )

    async def provision_project(
        self,
        *,
        order_id: int,
        tenant_project_name: str,
        allow_create: bool = False,
        before_create: Callable[[], Awaitable[bool]] | None = None,
    ) -> NeonTenantProject:
        """Create only after a durable ledger intent; otherwise reconcile read-only."""
        project_name = validate_tenant_project_name(order_id, tenant_project_name)
        if not isinstance(allow_create, bool):
            raise ValueError("allow_create must be a boolean.")
        if allow_create and not callable(before_create):
            raise ValueError("A durable before_create callback is required for project creation.")
        matches = await self._list_matching_projects(project_name)
        if len(matches) > 1:
            raise NeonProvisioningIdentityError(
                "Multiple Neon projects share this tenant identity; manual reconciliation is required."
            )
        if matches:
            return self._normalize_project(
                matches[0], expected_name=project_name, created=False
            )
        if not allow_create:
            raise NeonProvisioningReconciliationRequired(
                "No matching Neon project is visible, but the ledger does not authorize a first create request."
            )
        try:
            intent_recorded = await before_create()
        except asyncio.CancelledError:
            raise
        except Exception:
            raise NeonProvisioningReconciliationRequired(
                "The durable Neon create intent could not be recorded; no create request was sent."
            ) from None
        if intent_recorded is not True:
            raise NeonProvisioningReconciliationRequired(
                "The durable Neon create intent was not acquired; no create request was sent."
            )

        project_payload = {
            "project": {
                "name": project_name,
                "org_id": self.org_id,
                "region_id": self.region_id,
                "pg_version": self.pg_version,
                "settings": {"quota": dict(FREE_PILOT_QUOTAS)},
                "default_endpoint_settings": {
                    "autoscaling_limit_min_cu": 0.25,
                    "autoscaling_limit_max_cu": 2,
                    "suspend_timeout_seconds": 300,
                },
                "branch": {
                    "name": "main",
                    "database_name": "neondb",
                    "role_name": "neondb_owner",
                },
            }
        }
        try:
            status, body = await self._request(
                "POST", "/projects", payload=project_payload
            )
        except NeonProvisioningReconciliationRequired:
            return await self._reconcile_after_ambiguous_create(project_name)

        if status in {200, 201}:
            project = body.get("project")
            if not isinstance(project, Mapping):
                return await self._reconcile_after_ambiguous_create(project_name)
            return self._normalize_project(
                project,
                expected_name=project_name,
                created=True,
                operations=body.get("operations"),
                branch_info=body.get("branch"),
            )

        if status in {408, 409, 423, 429} or status >= 500:
            return await self._reconcile_after_ambiguous_create(project_name)

        raise NeonProvisioningError(
            f"Neon project creation was rejected (HTTP {status}); no automatic retry was attempted."
        )

    async def _reconcile_after_ambiguous_create(
        self, project_name: str
    ) -> NeonTenantProject:
        try:
            matches = await self._list_matching_projects(project_name)
        except NeonProvisioningError:
            raise NeonProvisioningReconciliationRequired(
                "Neon project creation may have succeeded; reconciliation is incomplete. Do not retry POST."
            ) from None
        if len(matches) == 1:
            return self._normalize_project(
                matches[0], expected_name=project_name, created=False
            )
        if len(matches) > 1:
            raise NeonProvisioningIdentityError(
                "Multiple Neon projects share this tenant identity; manual reconciliation is required."
            )
        raise NeonProvisioningReconciliationRequired(
            "Neon project creation outcome is unresolved. Do not retry POST until the project list is reconciled."
        )


    async def wait_for_operations(
        self,
        *,
        project_id: str,
        operation_ids: tuple[str, ...] | list[str],
        timeout_seconds: float = 300,
        poll_interval_seconds: float = 2,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> tuple[str, ...]:
        """Wait for known Neon operations; never treat unknown states as success."""
        if not isinstance(project_id, str) or not re.fullmatch(r"[a-z0-9-]{1,60}", project_id):
            raise ValueError("project_id is invalid.")
        if not isinstance(operation_ids, (tuple, list)):
            raise ValueError("operation_ids must be a tuple or list.")
        normalized_ids: list[str] = []
        for operation_id in operation_ids:
            if not isinstance(operation_id, str) or not re.fullmatch(
                r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
                operation_id,
            ):
                raise ValueError("operation_ids contains an invalid operation ID.")
            if operation_id not in normalized_ids:
                normalized_ids.append(operation_id)
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not 1 <= timeout_seconds <= 900
        ):
            raise ValueError("timeout_seconds must be between 1 and 900.")
        if (
            isinstance(poll_interval_seconds, bool)
            or not isinstance(poll_interval_seconds, (int, float))
            or not 0.1 <= poll_interval_seconds <= 30
        ):
            raise ValueError("poll_interval_seconds must be between 0.1 and 30.")
        if not callable(sleep):
            raise TypeError("sleep must be an async callable.")
        if not normalized_ids:
            return ()

        loop = asyncio.get_running_loop()
        deadline = loop.time() + float(timeout_seconds)
        successful = {"finished", "skipped"}
        failed = {"failed", "error", "cancelled"}
        pending = {"scheduling", "running", "cancelling"}
        completed: dict[str, str] = {}

        while len(completed) < len(normalized_ids):
            for operation_id in normalized_ids:
                if operation_id in completed:
                    continue
                status_code, body = await self._request(
                    "GET",
                    f"/projects/{project_id}/operations/{operation_id}",
                )
                if status_code in {423, 429, 503}:
                    continue
                if status_code != 200:
                    raise NeonProvisioningError(
                        f"Neon operation status lookup failed (HTTP {status_code})."
                    )
                operation = body.get("operation")
                if not isinstance(operation, Mapping):
                    raise NeonProvisioningError("Neon operation response is malformed.")
                if operation.get("id") != operation_id:
                    raise NeonProvisioningIdentityError(
                        "Neon returned an operation with an unexpected identity."
                    )
                operation_status = operation.get("status")
                if operation_status in successful:
                    completed[operation_id] = operation_status
                elif operation_status in failed:
                    raise NeonProvisioningError(
                        f"Neon operation ended unsuccessfully ({operation_status})."
                    )
                elif operation_status not in pending:
                    raise NeonProvisioningError(
                        "Neon returned an unknown operation status; refusing to assume readiness."
                    )
            if len(completed) == len(normalized_ids):
                return tuple(completed[item] for item in normalized_ids)
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise NeonProvisioningReconciliationRequired(
                    "Neon operations did not reach a successful terminal state before the deadline."
                )
            await sleep(min(float(poll_interval_seconds), remaining))
        return tuple(completed[item] for item in normalized_ids)


async def aiohttp_neon_request_json(
    session: Any,
    method: str,
    url: str,
    *,
    headers: Mapping[str, str],
    params: Mapping[str, Any],
    payload: Mapping[str, Any] | None,
) -> tuple[int, Mapping[str, Any]]:
    """Small adapter for an aiohttp.ClientSession; response bodies stay in memory."""
    import aiohttp

    timeout = aiohttp.ClientTimeout(total=20)
    async with session.request(
        method,
        url,
        headers=dict(headers),
        params=dict(params),
        json=dict(payload) if payload is not None else None,
        timeout=timeout,
    ) as response:
        try:
            body = await response.json(content_type=None)
        except (aiohttp.ContentTypeError, ValueError):
            body = {}
        return response.status, body if isinstance(body, Mapping) else {}


class NeonRuntimeRoleApiAdapter:
    """Neon API adapter for runtime-role password reset and connection URI retrieval.

    The reset response contains a one-time password. It is intentionally
    discarded; the connection URI is fetched separately after operation
    completion and remains in memory only for verification and delivery.
    """

    def __init__(self, *, api_key: str, request_json: RequestJson) -> None:
        if not isinstance(api_key, str) or not api_key.strip():
            raise ValueError("NEON_API_KEY is required.")
        if not callable(request_json):
            raise TypeError("request_json must be callable.")
        self._api_key = api_key
        self._request_json = request_json

    async def _request(
        self, method: str, path: str, *, params: Mapping[str, Any] | None = None,
    ) -> tuple[int, Mapping[str, Any]]:
        from urllib.parse import quote

        del quote  # path segments are validated and quoted by the public methods.
        try:
            status, body = await self._request_json(
                method,
                f"{API_BASE_URL}{path}",
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
                params=dict(params or {}),
                payload={} if method == "POST" else None,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            raise NeonProvisioningReconciliationRequired(
                "Neon credential API outcome is unknown; reconcile the role before retrying."
            ) from None
        if not isinstance(status, int) or not isinstance(body, Mapping):
            raise NeonProvisioningError("Neon credential API returned an invalid response.")
        return status, body

    async def reset_password(
        self, *, project_id: str, branch_id: str, role_name: str,
    ) -> Mapping[str, Any]:
        from urllib.parse import quote

        for value, pattern, field in (
            (project_id, r"[a-z0-9-]{1,60}", "project_id"),
            (branch_id, r"br-[a-z0-9-]{1,60}", "branch_id"),
            (role_name, r"[a-z][a-z0-9_]{0,62}", "role_name"),
        ):
            if not isinstance(value, str) or not re.fullmatch(pattern, value):
                raise ValueError(f"{field} is invalid.")
        path = (
            f"/projects/{quote(project_id, safe='')}/branches/"
            f"{quote(branch_id, safe='')}/roles/{quote(role_name, safe='')}/reset_password"
        )
        status, body = await self._request("POST", path)
        if status != 200:
            if status in {408, 423, 429, 503} or status >= 500:
                raise NeonProvisioningReconciliationRequired(
                    "Neon password reset outcome is uncertain; inspect the role and operations before retrying."
                )
            raise NeonProvisioningError(
                f"Neon password reset was rejected (HTTP {status})."
            )
        role = body.get("role")
        if not isinstance(role, Mapping) or role.get("name") != role_name:
            raise NeonProvisioningIdentityError(
                "Neon password reset returned an unexpected role identity."
            )
        operations = body.get("operations")
        if not isinstance(operations, list) or not operations:
            raise NeonProvisioningError("Neon password reset returned no operation records.")
        # Do not return or retain the one-time password from role.password.
        safe_role = {"name": role_name}
        safe_operations = []
        for operation in operations:
            if not isinstance(operation, Mapping):
                raise NeonProvisioningError("Neon password reset operation is malformed.")
            safe_operations.append({"id": operation.get("id")})
        return {"role": safe_role, "operations": safe_operations}

    async def get_connection_uri(
        self, *, project_id: str, branch_id: str, database_name: str, role_name: str,
    ) -> str:
        from urllib.parse import quote

        for value, pattern, field in (
            (project_id, r"[a-z0-9-]{1,60}", "project_id"),
            (branch_id, r"br-[a-z0-9-]{1,60}", "branch_id"),
            (database_name, r"[a-z][a-z0-9_]{0,62}", "database_name"),
            (role_name, r"[a-z][a-z0-9_]{0,62}", "role_name"),
        ):
            if not isinstance(value, str) or not re.fullmatch(pattern, value):
                raise ValueError(f"{field} is invalid.")
        path = f"/projects/{quote(project_id, safe='')}/connection_uri"
        status, body = await self._request(
            "GET",
            path,
            params={"branch_id": branch_id, "database_name": database_name, "role_name": role_name},
        )
        if status != 200:
            raise NeonProvisioningError(
                f"Neon connection URI lookup failed (HTTP {status})."
            )
        uri = body.get("uri", body.get("connection_uri"))
        if not isinstance(uri, str) or not uri or len(uri) > 8192:
            raise NeonProvisioningError("Neon connection URI response is malformed.")
        return uri
