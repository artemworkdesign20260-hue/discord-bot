"""Restricted-role PostgreSQL admission client for signed broker requests.

The pool must authenticate as a login mapped to exactly one tenant in
sandbox_broker_tenant_principals. This adapter invokes only the
SECURITY DEFINER admission procedure; it never queries or writes broker tables.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from sandbox_broker_postgres import (
    BrokerIdempotencyConflict,
    BrokerPersistenceError,
    BrokerQuotaExceeded,
    BrokerReplayError,
    _record_from_row,
    _validated_record,
)


class PostgresBrokerAdmissionClient:
    """Accept validated requests through the tenant-bound API procedure."""

    def __init__(
        self, pool: Any, *, clock: Callable[[], datetime] | None = None
    ):
        if pool is None or not callable(getattr(pool, "acquire", None)):
            raise TypeError("an asyncpg-compatible pool is required")
        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable")
        self._pool = pool
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    async def accept_request(
        self, validated_request: Mapping[str, Any]
    ) -> tuple[dict[str, Any], bool]:
        record = _validated_record(validated_request, now=self._clock())
        try:
            async with self._pool.acquire() as connection:
                row = await connection.fetchrow(
                    "SELECT job_record, created "
                    "FROM public.sandbox_broker_accept_own_job($1::jsonb)",
                    json.dumps(record, sort_keys=True, separators=(",", ":")),
                )
        except Exception as exc:
            sqlstate = getattr(exc, "sqlstate", None)
            message = str(exc).lower()
            if sqlstate == "54000":
                raise BrokerQuotaExceeded("broker active-job quota is full") from None
            if sqlstate == "42501":
                raise BrokerPersistenceError(
                    "database principal is not authorized for this tenant"
                ) from None
            if sqlstate == "23505":
                if "idempotency key" in message:
                    raise BrokerIdempotencyConflict(
                        "idempotency key belongs to a different request"
                    ) from None
                raise BrokerReplayError(
                    "job ID or request nonce has already been consumed"
                ) from None
            raise

        if row is None or type(row["created"]) is not bool:
            raise BrokerPersistenceError("admission procedure returned an invalid response")
        accepted = _record_from_row({"record": row["job_record"]})
        if accepted["tenant_id"] != record["tenant_id"]:
            raise BrokerPersistenceError("admission procedure returned another tenant's job")
        if accepted["request_fingerprint"] != record["request_fingerprint"]:
            raise BrokerPersistenceError("admission procedure returned a different request")
        return accepted, row["created"]
