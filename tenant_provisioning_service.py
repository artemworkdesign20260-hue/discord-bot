"""Orchestrate one Neon project against the durable Grox tenant ledger.

This service is intentionally not called by main.py while Bot 2 provisioning is
still blocked. It uses short-lived control-plane DB connections and never holds
a database transaction open across a Neon HTTP request.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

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
    mark_tenant_reconciliation_required,
    release_tenant_lease,
)


@dataclass(frozen=True)
class TenantProjectProvisioningOutcome:
    status: str
    project_id: str | None = None
    branch_id: str | None = None
    created: bool = False
    attempt_count: int | None = None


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
            raise TenantLedgerError("Stored Neon operation IDs are malformed.") from None
    if not isinstance(persisted_operation_ids, (list, tuple)) or any(
        not isinstance(item, str) for item in persisted_operation_ids
    ):
        raise TenantLedgerError("Stored Neon operation IDs are malformed.")

    async def record_create_intent() -> bool:
        async with pool.acquire() as connection:
            return await mark_tenant_create_intent(
                connection,
                order_id=order_id,
                lease_token=lease_token,
            )

    lease_released = False
    try:
        try:
            project = await provisioner.provision_project(
                order_id=order_id,
                tenant_project_name=tenant_project_name,
                allow_create=allow_create,
                before_create=record_create_intent if allow_create else None,
            )
            operation_ids = tuple(project.operation_ids) or tuple(persisted_operation_ids)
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
