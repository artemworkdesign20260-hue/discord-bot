"""Orchestrate one Neon project against the durable Grox tenant ledger.

This service is intentionally not called by main.py while Bot 2 provisioning is
still blocked. It uses short-lived control-plane DB connections and never holds
a database transaction open across a Neon HTTP request.
"""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from typing import Any, Mapping

from neon_owner_sql import NeonOwnerSqlSession
from neon_runtime_role_provisioner import (
    NeonRuntimeRole,
    NeonRuntimeRoleError,
    provision_neon_runtime_role,
)

from neon_tenant_provisioner import (
    NeonProvisioningError,
    NeonTenantProject,
    NeonTenantProjectProvisioner,
)
from tenant_provisioning_ledger import (
    TenantLedgerError,
    claim_tenant_lease,
    ensure_tenant_record,
    mark_tenant_create_intent,
    mark_tenant_project_created,
    persist_tenant_operation_ids,
    persist_tenant_credential_operation_ids,
    mark_tenant_credential_reset_intent,
    mark_tenant_credential_ready,
    mark_tenant_reconciliation_required,
    release_tenant_lease,
    renew_tenant_lease,
)


@dataclass(frozen=True)
class TenantProjectProvisioningOutcome:
    status: str
    project_id: str | None = None
    branch_id: str | None = None
    created: bool = False
    attempt_count: int | None = None


@dataclass(frozen=True)
class TenantCredentialProvisioningOutcome:
    status: str
    role_name: str | None = None
    branch_id: str | None = None
    attempt_count: int | None = None


_OPERATION_ID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def _valid_operation_ids(value: Any) -> bool:
    return (
        isinstance(value, (list, tuple))
        and len(value) <= 20
        and all(isinstance(item, str) and _OPERATION_ID_RE.fullmatch(item) for item in value)
        and len(set(value)) == len(value)
    )


async def _reconcile_and_release_lease(
    pool: Any, *, order_id: int, lease_token: Any, error_code: str
) -> bool:
    async with pool.acquire() as connection:
        async with connection.transaction():
            recorded = await mark_tenant_reconciliation_required(
                connection, order_id=order_id, lease_token=lease_token,
                error_code=error_code,
            )
            released = await release_tenant_lease(
                connection, order_id=order_id, lease_token=lease_token
            )
    return recorded and released


async def provision_tenant_runtime_credentials(
    pool: Any,
    *,
    order_id: int,
    tenant_project_name: str,
    neon_org_id: str,
    neon_region_id: str,
    runtime_role_name: str,
    runtime_role_kwargs: Mapping[str, Any],
) -> TenantCredentialProvisioningOutcome:
    """Lease-fence the runtime-role stage and persist reset operation IDs before polling.

    Provider/owner-SQL/Render callbacks are supplied by the caller. Project and
    branch identity always come from the ledger, never from caller overrides.
    """
    if pool is None:
        raise TenantLedgerError("Grox control-plane database is unavailable.")
    if not isinstance(runtime_role_kwargs, Mapping):
        raise TypeError("runtime_role_kwargs must be a mapping.")
    async with pool.acquire() as connection:
        async with connection.transaction():
            ledger_row = await ensure_tenant_record(
                connection,
                order_id=order_id,
                tenant_project_name=tenant_project_name,
                neon_org_id=neon_org_id,
                neon_region_id=neon_region_id,
            )
            if ledger_row.get("status") in {"credential_ready", "ready"}:
                return TenantCredentialProvisioningOutcome(
                    status=ledger_row["status"],
                    role_name=ledger_row.get("runtime_role_name"),
                    branch_id=ledger_row.get("neon_branch_id"),
                )
            claim = await claim_tenant_lease(
                connection, order_id=order_id, lease_seconds=900
            )
    if claim is None:
        return TenantCredentialProvisioningOutcome(status="busy")

    lease_token = claim.get("lease_token")
    attempt_count = claim.get("attempt_count")
    project_id = claim.get("neon_project_id")
    branch_id = claim.get("neon_branch_id")
    render_service_id = claim.get("render_service_id")
    if not lease_token:
        raise TenantLedgerError("Tenant credential lease has no fencing token.")
    if not all(isinstance(value, str) and value for value in (project_id, branch_id, render_service_id)):
        async with pool.acquire() as connection:
            await release_tenant_lease(connection, order_id=order_id, lease_token=lease_token)
        return TenantCredentialProvisioningOutcome(
            status="project_or_render_not_ready", attempt_count=attempt_count
        )

    reset_attempted = claim.get("credential_reset_attempted_at") is not None
    persisted_credential_ids = claim.get("credential_operation_ids") or []
    if isinstance(persisted_credential_ids, str):
        try:
            persisted_credential_ids = json.loads(persisted_credential_ids)
        except (TypeError, ValueError):
            persisted_credential_ids = None
    if not _valid_operation_ids(persisted_credential_ids):
        reconciled = await _reconcile_and_release_lease(
            pool, order_id=order_id, lease_token=lease_token,
            error_code="CREDENTIAL_OPERATION_IDS_MALFORMED",
        )
        return TenantCredentialProvisioningOutcome(
            status="needs_reconciliation" if reconciled else "lease_lost",
            attempt_count=attempt_count,
        )
    if reset_attempted != bool(persisted_credential_ids):
        # Reset POST may have been accepted but its IDs were not durably saved,
        # or ledger state is inconsistent. Do not guess or repeat the POST.
        reconciled = await _reconcile_and_release_lease(
            pool, order_id=order_id, lease_token=lease_token,
            error_code="CREDENTIAL_RESET_OUTCOME_UNKNOWN",
        )
        return TenantCredentialProvisioningOutcome(
            status="needs_reconciliation" if reconciled else "lease_lost",
            attempt_count=attempt_count,
        )

    delivery_callback = runtime_role_kwargs.get("deliver_connection_uri")
    owner_uri = runtime_role_kwargs.get("owner_connection_uri")
    owner_hostname = runtime_role_kwargs.get("owner_expected_hostname")
    database_name = runtime_role_kwargs.get("database_name")
    owner_role = runtime_role_kwargs.get("database_owner_role")
    schema_name = runtime_role_kwargs.get("schema_name")
    if (
        not callable(delivery_callback)
        or not all(isinstance(value, str) and value for value in (
            owner_uri, owner_hostname, database_name, owner_role, schema_name
        ))
    ):
        async with pool.acquire() as connection:
            await release_tenant_lease(
                connection, order_id=order_id, lease_token=lease_token
            )
        raise TypeError(
            "Tenant credential stage requires a verified owner URI, database identity, schema, and Render delivery callback."
        )
    async def ensure_live_lease() -> bool:
        async with pool.acquire() as connection:
            return await renew_tenant_lease(
                connection, order_id=order_id, lease_token=lease_token,
                lease_seconds=900,
            )

    async def mark_reset_intent(**identity: Any) -> bool:
        expected_identity = {
            "project_id": project_id,
            "branch_id": branch_id,
            "role_name": runtime_role_name,
        }
        if any(
            key in identity and identity[key] != expected
            for key, expected in expected_identity.items()
        ) or set(identity) - set(expected_identity):
            return False
        async with pool.acquire() as connection:
            return await mark_tenant_credential_reset_intent(
                connection, order_id=order_id, lease_token=lease_token
            )

    async def persist_operation_ids(*, operation_ids: tuple[str, ...], **identity: Any) -> bool:
        # The runtime-role helper may report identity values, but the ledger
        # claim is authoritative. Reject any callback identity drift.
        expected_identity = {
            "project_id": project_id,
            "branch_id": branch_id,
            "role_name": runtime_role_name,
        }
        if any(
            key in identity and identity[key] != expected
            for key, expected in expected_identity.items()
        ):
            return False
        if set(identity) - set(expected_identity):
            return False
        async with pool.acquire() as connection:
            return await persist_tenant_credential_operation_ids(
                connection,
                order_id=order_id,
                lease_token=lease_token,
                operation_ids=list(operation_ids),
            )

    kwargs = dict(runtime_role_kwargs)
    for private_key in ("owner_connection_uri", "owner_expected_hostname"):
        kwargs.pop(private_key, None)

    async def deliver_to_ledger_service(uri: str) -> bool:
        # Bind the secret handoff to the Render service ID recorded in the
        # same tenant ledger row; callers cannot accidentally select another
        # service through an unrelated mutable setting.
        return await delivery_callback(uri, service_id=render_service_id)

    # These values are authoritative ledger/control-plane state.
    kwargs.update(
        project_id=project_id,
        branch_id=branch_id,
        role_name=runtime_role_name,
        expected_hostname=owner_hostname,
        persist_operation_ids=persist_operation_ids,
        mark_reset_intent=mark_reset_intent,
        resume_operation_ids=tuple(persisted_credential_ids),
        ensure_live_lease=ensure_live_lease,
        deliver_connection_uri=deliver_to_ledger_service,
    )
    lease_released = False
    try:
        owner_session = NeonOwnerSqlSession(
            connection_uri=owner_uri,
            expected_hostname=owner_hostname,
            expected_database=database_name,
            expected_owner_role=owner_role,
        )
        async with owner_session as owner_sql:
            kwargs["execute_sql"] = owner_sql.execute_sql
            kwargs["create_role"] = owner_sql.create_runtime_role
            kwargs["inspect_role"] = owner_sql.inspect_role
            try:
                result = await provision_neon_runtime_role(**kwargs)
            except NeonRuntimeRoleError:
                raise
        if not isinstance(result, NeonRuntimeRole) or result.role_name != runtime_role_name or result.branch_id != branch_id:
            raise TenantLedgerError("Runtime-role provisioner returned mismatched tenant identity.")
        if await ensure_live_lease() is not True:
            return TenantCredentialProvisioningOutcome(
                status="lease_lost", attempt_count=attempt_count
            )
        async with pool.acquire() as connection:
            async with connection.transaction():
                recorded = await mark_tenant_credential_ready(
                    connection,
                    order_id=order_id,
                    lease_token=lease_token,
                    runtime_role_name=runtime_role_name,
                )
                if not recorded:
                    return TenantCredentialProvisioningOutcome(
                        status="lease_lost", attempt_count=attempt_count
                    )
                # mark_tenant_credential_ready clears the exact lease token
                # atomically with the terminal state transition.
        lease_released = True
        return TenantCredentialProvisioningOutcome(
            status="credential_ready",
            role_name=runtime_role_name,
            branch_id=branch_id,
            attempt_count=attempt_count,
        )
    finally:
        if not lease_released:
            async with pool.acquire() as connection:
                await release_tenant_lease(
                    connection, order_id=order_id, lease_token=lease_token
                )


async def provision_tenant_neon_project(
    pool: Any,
    provisioner: NeonTenantProjectProvisioner,
    *,
    order_id: int,
    tenant_project_name: str,
    neon_org_id: str,
    neon_region_id: str,
) -> TenantProjectProvisioningOutcome:
    """Claim, reconcile/create once, persist verified IDs, and release the lease."""
    if pool is None:
        raise TenantLedgerError("Grox control-plane database is unavailable.")
    if not isinstance(provisioner, NeonTenantProjectProvisioner):
        raise TypeError("provisioner must be a NeonTenantProjectProvisioner.")

    async with pool.acquire() as connection:
        async with connection.transaction():
            ledger_row = await ensure_tenant_record(
                connection,
                order_id=order_id,
                tenant_project_name=tenant_project_name,
                neon_org_id=neon_org_id,
                neon_region_id=neon_region_id,
            )
            terminal_status = ledger_row.get("status")
            if terminal_status in {"ready", "credential_ready", "deleted", "cleanup_pending"}:
                return TenantProjectProvisioningOutcome(
                    status=terminal_status,
                    project_id=ledger_row.get("neon_project_id"),
                    branch_id=ledger_row.get("neon_branch_id"),
                )
            claim = await claim_tenant_lease(
                connection, order_id=order_id, lease_seconds=900
            )
    if claim is None:
        return TenantProjectProvisioningOutcome(status="busy")

    lease_token = claim.get("lease_token")
    if lease_token is None:
        raise TenantLedgerError("Tenant lease claim did not return a fencing token.")
    attempt_count = claim.get("attempt_count")
    allow_create = claim.get("create_attempted_at") is None
    persisted_operation_ids = claim.get("neon_operation_ids") or []
    # asyncpg's default json/jsonb codec returns text unless a custom codec is installed.
    if isinstance(persisted_operation_ids, str):
        try:
            persisted_operation_ids = json.loads(persisted_operation_ids)
        except (TypeError, ValueError):
            persisted_operation_ids = None
    if not _valid_operation_ids(persisted_operation_ids):
        reconciled = await _reconcile_and_release_lease(
            pool, order_id=order_id, lease_token=lease_token,
            error_code="NEON_OPERATION_IDS_MALFORMED",
        )
        return TenantProjectProvisioningOutcome(
            status="needs_reconciliation" if reconciled else "lease_lost",
            attempt_count=attempt_count,
        )

    async def record_create_intent() -> bool:
        async with pool.acquire() as connection:
            return await mark_tenant_create_intent(
                connection,
                order_id=order_id,
                lease_token=lease_token,
            )

    async def ensure_live_lease() -> bool:
        async with pool.acquire() as connection:
            return await renew_tenant_lease(
                connection, order_id=order_id, lease_token=lease_token,
                lease_seconds=900,
            )

    lease_released = False
    try:
        try:
            project = await provisioner.provision_project(
                order_id=order_id,
                tenant_project_name=tenant_project_name,
                allow_create=allow_create,
                before_create=record_create_intent if allow_create else None,
                ensure_live_lease=ensure_live_lease if allow_create else None,
            )
            operation_ids = tuple(project.operation_ids) or tuple(persisted_operation_ids)
            if not operation_ids and (
                project.created or claim.get("create_attempted_at") is not None
            ):
                # A newly created project, or a project discovered after a
                # previously recorded create intent, must have its original
                # operation IDs durably tracked before it can be marked ready.
                # A project-list match alone does not prove its initial branch
                # and compute operations have completed.
                raise NeonProvisioningError(
                    "Neon project is visible but its create operations are not tracked; manual reconciliation is required."
                )
            if project.operation_ids:
                async with pool.acquire() as connection:
                    stored = await persist_tenant_operation_ids(
                        connection,
                        order_id=order_id,
                        lease_token=lease_token,
                        operation_ids=list(project.operation_ids),
                    )
                if not stored:
                    return TenantProjectProvisioningOutcome(
                        status="lease_lost",
                        attempt_count=attempt_count,
                    )
            if operation_ids:
                await provisioner.wait_for_operations(
                    project_id=project.project_id,
                    operation_ids=operation_ids,
                    ensure_live_lease=ensure_live_lease,
                )
        except NeonProvisioningError:
            async with pool.acquire() as connection:
                async with connection.transaction():
                    recorded = await mark_tenant_reconciliation_required(
                        connection,
                        order_id=order_id,
                        lease_token=lease_token,
                        error_code="NEON_RECONCILIATION_REQUIRED",
                    )
                    released = await release_tenant_lease(
                        connection,
                        order_id=order_id,
                        lease_token=lease_token,
                    )
            lease_released = released
            if not recorded or not released:
                return TenantProjectProvisioningOutcome(
                    status="lease_lost",
                    attempt_count=attempt_count,
                )
            return TenantProjectProvisioningOutcome(
                status="needs_reconciliation",
                attempt_count=attempt_count,
            )

        if not isinstance(project, NeonTenantProject):
            raise TenantLedgerError("Neon provisioner returned an invalid project result.")
        async with pool.acquire() as connection:
            async with connection.transaction():
                recorded = await mark_tenant_project_created(
                    connection,
                    order_id=order_id,
                    lease_token=lease_token,
                    project_id=project.project_id,
                    branch_id=project.branch_id,
                )
                if not recorded:
                    return TenantProjectProvisioningOutcome(
                        status="lease_lost",
                        attempt_count=attempt_count,
                    )
                released = await release_tenant_lease(
                    connection,
                    order_id=order_id,
                    lease_token=lease_token,
                )
                if not released:
                    raise TenantLedgerError(
                        "Tenant project was recorded but its lease could not be released."
                    )
        lease_released = True
        return TenantProjectProvisioningOutcome(
            status="project_created",
            project_id=project.project_id,
            branch_id=project.branch_id,
            created=project.created,
            attempt_count=attempt_count,
        )
    except asyncio.CancelledError:
        raise
    finally:
        if not lease_released:
            async with pool.acquire() as connection:
                await release_tenant_lease(
                    connection,
                    order_id=order_id,
                    lease_token=lease_token,
                )
