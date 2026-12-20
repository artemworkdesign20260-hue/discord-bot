"""Authenticated broker request orchestration.

The HTTP/API layer must derive authenticated_tenant_id from a verified
principal (for example, a mTLS client certificate or an independently
authenticated API credential). Never copy it from request JSON or headers
that have not already been authenticated.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

from sandbox_broker_auth import verify_signed_job_request
from sandbox_broker_api import PostgresBrokerAdmissionClient


async def accept_signed_request(
    raw_envelope: str | bytes,
    *,
    authenticated_tenant_id: str,
    trusted_keys: Mapping[str, bytes],
    trusted_key_tenants: Mapping[str, str],
    store: PostgresBrokerAdmissionClient,
    now: datetime | None = None,
    max_bundle_bytes: int = 20 * 1024 * 1024,
) -> tuple[dict[str, Any], bool]:
    """Verify tenant-bound signature and durably accept one idempotent job.

    The tenant identity is an input from the already-authenticated transport
    boundary. This function intentionally has no HTTP framework, credential
    parser, key loader, or network listener and must not be exposed directly
    to untrusted callers.
    """
    if not callable(getattr(store, "accept_request", None)):
        raise TypeError("store must provide async accept_request")
    request = verify_signed_job_request(
        raw_envelope,
        trusted_keys=trusted_keys,
        trusted_key_tenants=trusted_key_tenants,
        expected_tenant_id=authenticated_tenant_id,
        now=now,
        max_bundle_bytes=max_bundle_bytes,
    )
    return await store.accept_request(request)
