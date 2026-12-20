"""Tenant-scoped broker API client.

The connection must authenticate as a database login mapped to exactly one
tenant in sandbox_broker_tenant_principals. Tenant identity is never accepted
as a method argument and is derived by the SECURITY DEFINER procedure.
"""
from __future__ import annotations

import re
from typing import Any


_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class PostgresBrokerTenantClient:
    """Call tenant-bound broker API procedures without direct table SQL."""

    def __init__(self, pool: Any):
        if pool is None or not callable(getattr(pool, "acquire", None)):
            raise TypeError("an asyncpg-compatible pool is required")
        self._pool = pool

    async def request_cancel(self, *, job_id: str) -> bool:
        if type(job_id) is not str or not _SAFE_ID.fullmatch(job_id):
            raise ValueError("job_id must be a safe bounded identifier")
        async with self._pool.acquire() as connection:
            result = await connection.fetchval(
                "SELECT public.sandbox_broker_cancel_own_job($1)",
                job_id,
            )
        if type(result) is not bool:
            raise RuntimeError("tenant cancellation procedure returned an invalid response")
        return result
