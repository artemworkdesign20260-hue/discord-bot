"""Atomic, lease-fenced persistence for per-order Neon tenant provisioning.

These helpers use only the Grox control-plane database. They persist resource
identifiers and lifecycle metadata, never API keys, passwords, or connection URIs.
"""
from __future__ import annotations

import json
import re
import uuid
from typing import Any, Mapping

from neon_tenant_provisioner import validate_tenant_project_name


TABLE = "public.grox_tenant_database_provisioning"
PROVISIONABLE_STATES = (
    "requested",
    "creating",
    "project_created",
    "credential_ready",
    "retryable_error",
    "needs_reconciliation",
)


class TenantLedgerError(RuntimeError):
    """Safe ledger error without database payloads or credentials."""


def _positive_int(value: int, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field} must be a positive integer.")
    return value


def _lease_token(value: uuid.UUID | str) -> uuid.UUID:
    try:
        token = value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        raise ValueError("lease_token must be a UUID.") from None
    if token.int == 0:
        raise ValueError("lease_token must not be the nil UUID.")
    return token


def _row_dict(row: Any) -> dict[str, Any]:
    if row is None:
        raise TenantLedgerError("Tenant provisioning ledger row was not found.")
    try:
        return dict(row)
    except (TypeError, ValueError):
        raise TenantLedgerError("Tenant provisioning ledger returned an invalid row.") from None


async def ensure_tenant_record(
    connection: Any,
    *,
    order_id: int,
    tenant_project_name: str,
    neon_org_id: str,
    neon_region_id: str,
) -> dict[str, Any]:
    """Insert once per order; reject any later identity/configuration drift."""
    _positive_int(order_id, "order_id")
    validate_tenant_project_name(order_id, tenant_project_name)
    if not isinstance(neon_org_id, str) or not re.fullmatch(r"[a-z0-9-]{1,60}", neon_org_id):
        raise ValueError("neon_org_id is invalid.")
    if not isinstance(neon_region_id, str) or not re.fullmatch(r"[a-z0-9-]{1,64}", neon_region_id):
        raise ValueError("neon_region_id is invalid.")

    row = await connection.fetchrow(
        f"""
        INSERT INTO {TABLE} (
            order_id, tenant_key, neon_org_id, neon_project_name, neon_region_id
        )
        VALUES ($1, $2, $3, $2, $4)
        ON CONFLICT (order_id) DO NOTHING
        RETURNING *
        """,
        order_id,
        tenant_project_name,
        neon_org_id,
        neon_region_id,
    )
    if row is None:
        row = await connection.fetchrow(
            f"SELECT * FROM {TABLE} WHERE order_id = $1",
            order_id,
        )
    result = _row_dict(row)
    expected = {
        "order_id": order_id,
        "tenant_key": tenant_project_name,
        "neon_project_name": tenant_project_name,
        "neon_org_id": neon_org_id,
        "neon_region_id": neon_region_id,
    }
    for field, value in expected.items():
        if result.get(field) != value:
            raise TenantLedgerError(
                f"Stored tenant provisioning identity mismatch for {field}."
            )
    return result


async def claim_tenant_lease(
    connection: Any,
    *,
    order_id: int,
    lease_seconds: int = 300,
) -> dict[str, Any] | None:
    """Atomically claim an unleased/expired row and increment its attempt count."""
    _positive_int(order_id, "order_id")
    if (
        isinstance(lease_seconds, bool)
        or not isinstance(lease_seconds, int)
        or not 30 <= lease_seconds <= 900
    ):
        raise ValueError("lease_seconds must be between 30 and 900.")
    token = uuid.uuid4()
    row = await connection.fetchrow(
        f"""
        UPDATE {TABLE}
        SET lease_token = $2,
            lease_expires_at = clock_timestamp() + make_interval(secs => $3),
            attempt_count = attempt_count + 1,
            updated_at = clock_timestamp()
        WHERE order_id = $1
          AND status = ANY($4::text[])
          AND (lease_token IS NULL OR lease_expires_at <= clock_timestamp())
        RETURNING *
        """,
        order_id,
        token,
        lease_seconds,
        list(PROVISIONABLE_STATES),
    )
    return dict(row) if row is not None else None


async def renew_tenant_lease(
    connection: Any,
    *,
    order_id: int,
    lease_token: uuid.UUID | str,
    lease_seconds: int = 300,
) -> bool:
    _positive_int(order_id, "order_id")
    token = _lease_token(lease_token)
    if (
        isinstance(lease_seconds, bool)
        or not isinstance(lease_seconds, int)
        or not 30 <= lease_seconds <= 900
    ):
        raise ValueError("lease_seconds must be between 30 and 900.")
    row = await connection.fetchrow(
        f"""
        UPDATE {TABLE}
        SET lease_expires_at = clock_timestamp() + make_interval(secs => $3),
            updated_at = clock_timestamp()
        WHERE order_id = $1
          AND lease_token = $2
          AND lease_expires_at > clock_timestamp()
          AND status = ANY($4::text[])
        RETURNING order_id
        """,
        order_id,
        token,
        lease_seconds,
        list(PROVISIONABLE_STATES),
    )
    return row is not None


async def mark_tenant_create_intent(
    connection: Any,
    *,
    order_id: int,
    lease_token: uuid.UUID | str,
) -> bool:
    """Durably fence the one allowed POST before sending it to Neon."""
    _positive_int(order_id, "order_id")
    token = _lease_token(lease_token)
    row = await connection.fetchrow(
        f"""
        UPDATE {TABLE}
        SET status = 'creating',
            create_attempted_at = clock_timestamp(),
            last_error_code = NULL,
            updated_at = clock_timestamp()
        WHERE order_id = $1
          AND lease_token = $2
          AND lease_expires_at > clock_timestamp()
          AND status = ANY($3::text[])
          AND create_attempted_at IS NULL
        RETURNING order_id
        """,
        order_id,
        token,
        ["requested", "needs_reconciliation", "retryable_error"],
    )
    return row is not None


async def mark_tenant_project_created(
    connection: Any,
    *,
    order_id: int,
    lease_token: uuid.UUID | str,
    project_id: str,
    branch_id: str | None,
) -> bool:
    """Persist verified resource IDs only while the caller owns a live lease."""
    _positive_int(order_id, "order_id")
    token = _lease_token(lease_token)
    if not isinstance(project_id, str) or not re.fullmatch(r"[a-z0-9-]{1,60}", project_id):
        raise ValueError("project_id is invalid.")
    if branch_id is not None and (
        not isinstance(branch_id, str) or not re.fullmatch(r"[a-z0-9-]{1,60}", branch_id)
    ):
        raise ValueError("branch_id is invalid.")
    row = await connection.fetchrow(
        f"""
        UPDATE {TABLE}
        SET status = 'project_created',
            neon_project_id = $3,
            neon_branch_id = COALESCE($4, neon_branch_id),
            project_created_at = COALESCE(project_created_at, clock_timestamp()),
            last_error_code = NULL,
            updated_at = clock_timestamp()
        WHERE order_id = $1
          AND lease_token = $2
          AND lease_expires_at > clock_timestamp()
          AND status = ANY($5::text[])
          AND (neon_project_id IS NULL OR neon_project_id = $3)
          AND (
              neon_branch_id IS NULL
              OR $4 IS NULL
              OR neon_branch_id = $4
          )
        RETURNING order_id
        """,
        order_id,
        token,
        project_id,
        branch_id,
        ["requested", "creating", "needs_reconciliation", "retryable_error", "project_created"],
    )
    return row is not None


async def persist_tenant_operation_ids(
    connection: Any,
    *,
    order_id: int,
    lease_token: uuid.UUID | str,
    operation_ids: list[str] | tuple[str, ...],
) -> bool:
    """Persist validated Neon operation IDs before waiting, fenced by live lease."""
    _positive_int(order_id, "order_id")
    token = _lease_token(lease_token)
    if not isinstance(operation_ids, (list, tuple)) or len(operation_ids) > 20:
        raise ValueError("operation_ids must contain at most 20 IDs.")
    normalized: list[str] = []
    for operation_id in operation_ids:
        if not isinstance(operation_id, str) or not re.fullmatch(
            r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
            operation_id,
        ):
            raise ValueError("operation_ids contains an invalid operation ID.")
        if operation_id not in normalized:
            normalized.append(operation_id)
    row = await connection.fetchrow(
        f"""
        UPDATE {TABLE}
        SET neon_operation_ids = $3::jsonb,
            updated_at = clock_timestamp()
        WHERE order_id = $1
          AND lease_token = $2
          AND lease_expires_at > clock_timestamp()
          AND status IN ('creating', 'needs_reconciliation', 'project_created')
          AND (
              neon_operation_ids = '[]'::jsonb
              OR neon_operation_ids = $3::jsonb
          )
        RETURNING order_id
        """,
        order_id,
        token,
        json.dumps(normalized),
    )
    return row is not None


async def mark_tenant_credential_reset_intent(
    connection: Any,
    *,
    order_id: int,
    lease_token: uuid.UUID | str,
) -> bool:
    """Durably record that the one-time password-reset POST may now be sent."""
    _positive_int(order_id, "order_id")
    token = _lease_token(lease_token)
    row = await connection.fetchrow(
        f"""
        UPDATE {TABLE}
        SET credential_reset_attempted_at = clock_timestamp(),
            updated_at = clock_timestamp()
        WHERE order_id = $1
          AND lease_token = $2
          AND lease_expires_at > clock_timestamp()
          AND status = 'project_created'
          AND credential_reset_attempted_at IS NULL
        RETURNING order_id
        """,
        order_id,
        token,
    )
    return row is not None


async def persist_tenant_credential_operation_ids(
    connection: Any,
    *,
    order_id: int,
    lease_token: uuid.UUID | str,
    operation_ids: list[str] | tuple[str, ...],
) -> bool:
    """Persist role/password apply_config IDs before polling, fenced by live lease."""
    _positive_int(order_id, "order_id")
    token = _lease_token(lease_token)
    if not isinstance(operation_ids, (list, tuple)) or not 1 <= len(operation_ids) <= 20:
        raise ValueError("credential operation_ids must contain between 1 and 20 IDs.")
    normalized: list[str] = []
    for operation_id in operation_ids:
        if not isinstance(operation_id, str) or not re.fullmatch(
            r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
            operation_id,
        ):
            raise ValueError("credential operation_ids contains an invalid operation ID.")
        if operation_id not in normalized:
            normalized.append(operation_id)
    # Append rather than replace: a worker may crash after Neon accepted a
    # password reset and its operation IDs were persisted, but before the
    # secret was delivered. A later fenced attempt may rotate again; preserve
    # the complete bounded audit trail while deduplicating IDs atomically.
    row = await connection.fetchrow(
        f"""
        UPDATE {TABLE}
        SET credential_operation_ids = (
                SELECT COALESCE(jsonb_agg(value ORDER BY value), '[]'::jsonb)
                FROM (
                    SELECT DISTINCT value
                    FROM jsonb_array_elements_text(
                        credential_operation_ids || $3::jsonb
                    ) AS operation_values(value)
                ) AS deduplicated
            ),
            updated_at = clock_timestamp()
        WHERE order_id = $1
          AND lease_token = $2
          AND lease_expires_at > clock_timestamp()
          AND status = 'project_created'
          AND (
              SELECT COUNT(DISTINCT value)
              FROM jsonb_array_elements_text(
                  credential_operation_ids || $3::jsonb
              ) AS operation_values(value)
          ) <= 20
        RETURNING order_id
        """,
        order_id,
        token,
        json.dumps(normalized),
    )
    return row is not None


async def persist_tenant_render_service_id(
    connection: Any,
    *,
    order_id: int,
    lease_token: uuid.UUID | str,
    service_id: str,
) -> bool:
    """Bind exactly one verified Render service ID to this tenant under the live lease."""
    _positive_int(order_id, "order_id")
    token = _lease_token(lease_token)
    if not isinstance(service_id, str) or not re.fullmatch(
        r"srv-[A-Za-z0-9-]{8,80}", service_id
    ):
        raise ValueError("render service ID is invalid.")
    row = await connection.fetchrow(
        f"""
        UPDATE {TABLE}
        SET render_service_id = $3,
            updated_at = clock_timestamp()
        WHERE order_id = $1
          AND lease_token = $2
          AND lease_expires_at > clock_timestamp()
          AND status = 'project_created'
          AND (render_service_id IS NULL OR render_service_id = $3)
        RETURNING order_id
        """,
        order_id,
        token,
        service_id,
    )
    return row is not None


async def mark_tenant_credential_ready(
    connection: Any,
    *,
    order_id: int,
    lease_token: uuid.UUID | str,
    runtime_role_name: str,
) -> bool:
    """Mark the role credential stored only after operation IDs were durably recorded."""
    _positive_int(order_id, "order_id")
    token = _lease_token(lease_token)
    if not isinstance(runtime_role_name, str) or not re.fullmatch(
        r"[a-z][a-z0-9_]{0,62}", runtime_role_name
    ):
        raise ValueError("runtime_role_name is invalid.")
    row = await connection.fetchrow(
        f"""
        UPDATE {TABLE}
        SET status = 'credential_ready',
            runtime_role_name = $3,
            lease_token = NULL,
            lease_expires_at = NULL,
            credential_ready_at = clock_timestamp(),
            updated_at = clock_timestamp()
        WHERE order_id = $1
          AND lease_token = $2
          AND lease_expires_at > clock_timestamp()
          AND status = 'project_created'
          AND render_service_id IS NOT NULL
          AND credential_operation_ids <> '[]'::jsonb
          AND (runtime_role_name IS NULL OR runtime_role_name = $3)
          AND credential_ready_at IS NULL
        RETURNING order_id
        """,
        order_id,
        token,
        runtime_role_name,
    )
    return row is not None


async def mark_tenant_reconciliation_required(
    connection: Any,
    *,
    order_id: int,
    lease_token: uuid.UUID | str,
    error_code: str = "NEON_OUTCOME_UNKNOWN",
) -> bool:
    _positive_int(order_id, "order_id")
    token = _lease_token(lease_token)
    if not isinstance(error_code, str) or not re.fullmatch(r"[A-Z0-9_]{1,64}", error_code):
        raise ValueError("error_code is invalid.")
    row = await connection.fetchrow(
        f"""
        UPDATE {TABLE}
        SET status = 'needs_reconciliation',
            last_error_code = $3,
            updated_at = clock_timestamp()
        WHERE order_id = $1
          AND lease_token = $2
          AND lease_expires_at > clock_timestamp()
          AND status = ANY($4::text[])
        RETURNING order_id
        """,
        order_id,
        token,
        error_code,
        ["creating", "project_created", "credential_ready", "needs_reconciliation", "retryable_error"],
    )
    return row is not None


async def release_tenant_lease(
    connection: Any,
    *,
    order_id: int,
    lease_token: uuid.UUID | str,
) -> bool:
    """Release only the exact fencing token; stale workers cannot release a new lease."""
    _positive_int(order_id, "order_id")
    token = _lease_token(lease_token)
    row = await connection.fetchrow(
        f"""
        UPDATE {TABLE}
        SET lease_token = NULL,
            lease_expires_at = NULL,
            updated_at = clock_timestamp()
        WHERE order_id = $1
          AND lease_token = $2
        RETURNING order_id
        """,
        order_id,
        token,
    )
    return row is not None


async def mark_tenant_render_deploy_intent(
    connection: Any,
    *,
    order_id: int,
    lease_token: uuid.UUID | str,
    commit_sha: str,
) -> bool:
    """Persist the one-time intent and immutable commit before the Render POST."""
    _positive_int(order_id, "order_id")
    token = _lease_token(lease_token)
    if not isinstance(commit_sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", commit_sha):
        raise ValueError("commit_sha must be a full Git commit hash.")
    row = await connection.fetchrow(
        f"""
        UPDATE {TABLE}
        SET render_deploy_attempted_at = clock_timestamp(),
            render_deploy_intended_commit_sha = $3,
            updated_at = clock_timestamp()
        WHERE order_id = $1
          AND lease_token = $2
          AND lease_expires_at > clock_timestamp()
          AND status = 'credential_ready'
          AND render_service_id IS NOT NULL
          AND render_deploy_attempted_at IS NULL
          AND render_deploy_intended_commit_sha IS NULL
          AND render_deploy_id IS NULL
        RETURNING order_id
        """,
        order_id,
        token,
        commit_sha,
    )
    return row is not None


async def persist_tenant_render_deploy_id(
    connection: Any,
    *,
    order_id: int,
    lease_token: uuid.UUID | str,
    service_id: str,
    deploy_id: str,
    commit_sha: str,
) -> bool:
    """Bind one exact Render deploy to its service and full Git commit."""
    _positive_int(order_id, "order_id")
    token = _lease_token(lease_token)
    if not isinstance(service_id, str) or not re.fullmatch(r"srv-[A-Za-z0-9-]{8,80}", service_id):
        raise ValueError("render service ID is invalid.")
    if not isinstance(deploy_id, str) or not re.fullmatch(r"dep-[A-Za-z0-9-]{8,100}", deploy_id):
        raise ValueError("render deploy ID is invalid.")
    if not isinstance(commit_sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", commit_sha):
        raise ValueError("commit_sha must be a full Git commit hash.")
    row = await connection.fetchrow(
        f"""
        UPDATE {TABLE}
        SET render_deploy_id = $4,
            render_deploy_commit_sha = $5,
            updated_at = clock_timestamp()
        WHERE order_id = $1
          AND lease_token = $2
          AND lease_expires_at > clock_timestamp()
          AND status = 'credential_ready'
          AND render_service_id = $3
          AND render_deploy_attempted_at IS NOT NULL
          AND render_deploy_intended_commit_sha = $5
          AND (render_deploy_id IS NULL OR render_deploy_id = $4)
          AND (render_deploy_commit_sha IS NULL OR render_deploy_commit_sha = $5)
        RETURNING order_id
        """,
        order_id,
        token,
        service_id,
        deploy_id,
        commit_sha,
    )
    return row is not None


async def mark_tenant_ready(
    connection: Any,
    *,
    order_id: int,
    lease_token: uuid.UUID | str,
    service_id: str,
    deploy_id: str,
    commit_sha: str,
) -> bool:
    """Mark tenant ready only after its exact persisted deploy is health-verified."""
    _positive_int(order_id, "order_id")
    token = _lease_token(lease_token)
    if not isinstance(service_id, str) or not re.fullmatch(r"srv-[A-Za-z0-9-]{8,80}", service_id):
        raise ValueError("render service ID is invalid.")
    if not isinstance(deploy_id, str) or not re.fullmatch(r"dep-[A-Za-z0-9-]{8,100}", deploy_id):
        raise ValueError("render deploy ID is invalid.")
    if not isinstance(commit_sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", commit_sha):
        raise ValueError("commit_sha must be a full Git commit hash.")
    row = await connection.fetchrow(
        f"""
        UPDATE {TABLE}
        SET status = 'ready',
            render_deployed_at = clock_timestamp(),
            ready_at = clock_timestamp(),
            lease_token = NULL,
            lease_expires_at = NULL,
            last_error_code = NULL,
            updated_at = clock_timestamp()
        WHERE order_id = $1
          AND lease_token = $2
          AND lease_expires_at > clock_timestamp()
          AND status = 'credential_ready'
          AND render_service_id = $3
          AND render_deploy_id = $4
          AND render_deploy_commit_sha = $5
          AND render_deploy_intended_commit_sha = $5
          AND render_deploy_attempted_at IS NOT NULL
          AND render_deployed_at IS NULL
        RETURNING order_id
        """,
        order_id,
        token,
        service_id,
        deploy_id,
        commit_sha,
    )
    return row is not None
