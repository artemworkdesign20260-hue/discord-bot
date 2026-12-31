"""Lease-fenced Render deployment stage for a provisioned tenant.

This stage remains opt-in and is not called by main.py. It never deploys
without a durable single-use ledger intent and never marks a tenant ready
until the exact recorded deployment is live and its own /health endpoint passes.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Awaitable, Callable

from render_tenant_http import aiohttp_render_request_json, aiohttp_tenant_health_check
from render_tenant_deploy import (
    RenderTenantDeployError,
    RenderTenantDeployReconciliationRequired,
    reconcile_tenant_deploy,
    trigger_tenant_deploy,
    wait_for_tenant_deploy,
)
from tenant_provisioning_ledger import (
    claim_tenant_lease,
    ensure_tenant_record,
    mark_tenant_reconciliation_required,
    mark_tenant_ready,
    mark_tenant_render_deploy_intent,
    persist_tenant_render_deploy_id,
    release_tenant_lease,
)


@dataclass(frozen=True)
class TenantRenderDeployOutcome:
    status: str
    service_id: str | None = None
    deploy_id: str | None = None
    commit_sha: str | None = None
    attempt_count: int | None = None


async def deploy_tenant_render_service(
    pool: Any,
    *,
    order_id: int,
    tenant_project_name: str,
    neon_org_id: str,
    neon_region_id: str,
    commit_sha: str,
    expected_bot_id: str,
    render_api_key: str,
    render_request_json: Callable[..., Awaitable[tuple[int, Any]]] | None = None,
    health_check: Callable[..., Awaitable[bool]] | None = None,
) -> TenantRenderDeployOutcome:
    """Trigger once, persist exact identity, wait for health, and mark ready."""
    if pool is None:
        raise ValueError("Grox control-plane database is unavailable.")
    if not isinstance(render_api_key, str) or not render_api_key.strip():
        raise ValueError("RENDER_API_KEY is required.")
    if not isinstance(commit_sha, str) or re.fullmatch(r"[0-9a-fA-F]{40}", commit_sha) is None:
        raise ValueError("commit_sha must be a full Git commit hash.")
    if not isinstance(expected_bot_id, str) or re.fullmatch(r"[0-9]{17,20}", expected_bot_id) is None:
        raise ValueError("expected_bot_id must be a Discord bot ID.")
    if render_request_json is None:
        render_request_json = aiohttp_render_request_json
    if health_check is None:
        health_check = aiohttp_tenant_health_check
    if not callable(render_request_json) or not callable(health_check):
        raise TypeError("Render API and health-check callbacks must be callable.")

    async with pool.acquire() as connection:
        async with connection.transaction():
            row = await ensure_tenant_record(
                connection,
                order_id=order_id,
                tenant_project_name=tenant_project_name,
                neon_org_id=neon_org_id,
                neon_region_id=neon_region_id,
            )
            if row.get("status") == "ready":
                return TenantRenderDeployOutcome(
                    status="ready",
                    service_id=row.get("render_service_id"),
                    deploy_id=row.get("render_deploy_id"),
                    commit_sha=row.get("render_deploy_commit_sha"),
                )
            if row.get("status") != "credential_ready":
                return TenantRenderDeployOutcome(status=str(row.get("status", "not_ready")))
            claim = await claim_tenant_lease(connection, order_id=order_id, lease_seconds=900)

    if claim is None:
        return TenantRenderDeployOutcome(status="busy")

    lease_token = claim.get("lease_token")
    attempt_count = claim.get("attempt_count")
    service_id = claim.get("render_service_id")
    deploy_id = claim.get("render_deploy_id")
    stored_commit = claim.get("render_deploy_commit_sha")
    intended_commit = claim.get("render_deploy_intended_commit_sha")
    intent_at = claim.get("render_deploy_attempted_at")
    if not lease_token:
        raise ValueError("Tenant Render deploy lease has no fencing token.")

    ready = False
    try:
        if not isinstance(service_id, str) or not service_id:
            raise RenderTenantDeployReconciliationRequired(
                "Tenant has no verified Render service identity."
            )
        async def persist_id(*, deploy_id: str, service_id: str, commit_id: str) -> bool:
            if service_id != claim.get("render_service_id") or commit_id != commit_sha:
                return False
            async with pool.acquire() as connection:
                return await persist_tenant_render_deploy_id(
                    connection,
                    order_id=order_id,
                    lease_token=lease_token,
                    service_id=service_id,
                    deploy_id=deploy_id,
                    commit_sha=commit_id,
                )

        if intent_at is not None:
            # The intended commit is persisted atomically with the intent.
            # Recovery is read-only and never triggers a second deploy POST.
            if intended_commit != commit_sha:
                raise RenderTenantDeployReconciliationRequired(
                    "Persisted deploy intent does not match the requested commit."
                )
            if isinstance(deploy_id, str):
                if stored_commit != intended_commit:
                    raise RenderTenantDeployReconciliationRequired(
                        "Persisted deploy ID is bound to a different commit."
                    )
            else:
                deploy_id = await reconcile_tenant_deploy(
                    api_key=render_api_key,
                    service_id=service_id,
                    commit_id=intended_commit,
                    intent_at=intent_at,
                    request_json=render_request_json,
                    persist_deploy_id=persist_id,
                )
        else:
            async def record_intent() -> bool:
                async with pool.acquire() as connection:
                    return await mark_tenant_render_deploy_intent(
                        connection,
                        order_id=order_id,
                        lease_token=lease_token,
                        commit_sha=commit_sha,
                    )

            deploy_id = await trigger_tenant_deploy(
                api_key=render_api_key,
                service_id=service_id,
                commit_id=commit_sha,
                request_json=render_request_json,
                record_deploy_intent=record_intent,
                persist_deploy_id=persist_id,
            )

        await wait_for_tenant_deploy(
            api_key=render_api_key,
            service_id=service_id,
            deploy_id=deploy_id,
            request_json=render_request_json,
            health_check=health_check,
            expected_bot_id=expected_bot_id,
            timeout_seconds=720,
        )
        async with pool.acquire() as connection:
            recorded = await mark_tenant_ready(
                connection,
                order_id=order_id,
                lease_token=lease_token,
                service_id=service_id,
                deploy_id=deploy_id,
                commit_sha=commit_sha,
            )
        if not recorded:
            return TenantRenderDeployOutcome(
                status="lease_lost",
                service_id=service_id,
                deploy_id=deploy_id,
                commit_sha=commit_sha,
                attempt_count=attempt_count,
            )
        ready = True
        return TenantRenderDeployOutcome(
            status="ready",
            service_id=service_id,
            deploy_id=deploy_id,
            commit_sha=commit_sha,
            attempt_count=attempt_count,
        )
    except RenderTenantDeployError:
        async with pool.acquire() as connection:
            recorded = await mark_tenant_reconciliation_required(
                connection,
                order_id=order_id,
                lease_token=lease_token,
                error_code="RENDER_DEPLOY_OUTCOME_UNKNOWN",
            )
        return TenantRenderDeployOutcome(
            status="needs_reconciliation" if recorded else "lease_lost",
            service_id=service_id,
            deploy_id=deploy_id,
            commit_sha=commit_sha,
            attempt_count=attempt_count,
        )
    finally:
        if not ready:
            async with pool.acquire() as connection:
                await release_tenant_lease(
                    connection, order_id=order_id, lease_token=lease_token
                )
