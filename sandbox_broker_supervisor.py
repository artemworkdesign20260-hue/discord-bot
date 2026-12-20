"""Read-only supervisor client for broker cleanup reconciliation.

The pool must authenticate as a login that inherits sandbox_broker_supervisor.
This client only lists bounded CLEANUP_PENDING metadata. It cannot finalize jobs,
release quota, or claim that a provider resource has been terminated.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any


_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_OUTCOME_CANDIDATES = {
    "FAIL", "CANNOT_VERIFY", "INFRA_ERROR", "TIMEOUT", "CANCELLED",
}
_EXPECTED_FIELDS = {
    "job_id", "tenant_id", "outcome_candidate", "revision", "updated_at",
}


class BrokerSupervisorError(RuntimeError):
    """Raised when the restricted supervisor persistence boundary fails."""


def _parse_queue(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            raise BrokerSupervisorError("cleanup queue response is malformed") from None
    if type(raw) is not list or len(raw) > 100:
        raise BrokerSupervisorError("cleanup queue response must be a bounded array")

    parsed: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if type(item) is not dict or set(item) != _EXPECTED_FIELDS:
            raise BrokerSupervisorError("cleanup queue item fields are invalid")
        job_id = item["job_id"]
        tenant_id = item["tenant_id"]
        candidate = item["outcome_candidate"]
        revision = item["revision"]
        updated_at = item["updated_at"]
        if type(job_id) is not str or not _SAFE_ID.fullmatch(job_id):
            raise BrokerSupervisorError("cleanup queue job ID is invalid")
        if type(tenant_id) is not str or not _SAFE_ID.fullmatch(tenant_id):
            raise BrokerSupervisorError("cleanup queue tenant ID is invalid")
        if job_id in seen:
            raise BrokerSupervisorError("cleanup queue contains duplicate job IDs")
        seen.add(job_id)
        if type(candidate) is not str or candidate not in _OUTCOME_CANDIDATES:
            raise BrokerSupervisorError("cleanup queue outcome candidate is invalid")
        if type(revision) is not int or revision < 0:
            raise BrokerSupervisorError("cleanup queue revision is invalid")
        if type(updated_at) is not str:
            raise BrokerSupervisorError("cleanup queue timestamp is invalid")
        try:
            parsed_timestamp = datetime.fromisoformat(
                updated_at[:-1] + "+00:00" if updated_at.endswith("Z") else updated_at
            )
        except ValueError:
            raise BrokerSupervisorError("cleanup queue timestamp is malformed") from None
        if (
            parsed_timestamp.tzinfo is None
            or parsed_timestamp.utcoffset() != timezone.utc.utcoffset(parsed_timestamp)
        ):
            raise BrokerSupervisorError("cleanup queue timestamp must be UTC")
        parsed.append({
            "job_id": job_id,
            "tenant_id": tenant_id,
            "outcome_candidate": candidate,
            "revision": revision,
            "updated_at": updated_at,
        })
    return parsed


class PostgresBrokerSupervisorClient:
    """Read cleanup-pending metadata through the supervisor-only procedure."""

    def __init__(self, pool: Any):
        if pool is None or not callable(getattr(pool, "acquire", None)):
            raise TypeError("an asyncpg-compatible pool is required")
        self._pool = pool

    async def list_cleanup_pending(
        self,
        *,
        limit: int = 50,
        after_updated_at: str | None = None,
        after_job_id: str | None = None,
    ) -> list[dict[str, Any]]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be an integer between 1 and 100")
        if (after_updated_at is None) != (after_job_id is None):
            raise ValueError("both cursor fields must be supplied together")
        cursor_timestamp = None
        if after_updated_at is not None:
            if type(after_updated_at) is not str:
                raise ValueError("after_updated_at must be a timezone-aware ISO timestamp")
            if type(after_job_id) is not str or not _SAFE_ID.fullmatch(after_job_id):
                raise ValueError("after_job_id must be a safe bounded identifier")
            try:
                cursor_timestamp = datetime.fromisoformat(
                    after_updated_at[:-1] + "+00:00"
                    if after_updated_at.endswith("Z") else after_updated_at
                )
            except ValueError:
                raise ValueError("after_updated_at must be a timezone-aware ISO timestamp") from None
            if (
                cursor_timestamp.tzinfo is None
                or cursor_timestamp.utcoffset() != timezone.utc.utcoffset(cursor_timestamp)
            ):
                raise ValueError("after_updated_at must be UTC")
        try:
            async with self._pool.acquire() as connection:
                raw = await connection.fetchval(
                    "SELECT public.sandbox_broker_list_cleanup_pending($1, $2, $3)",
                    limit,
                    cursor_timestamp,
                    after_job_id,
                )
        except Exception as exc:
            if getattr(exc, "sqlstate", None) == "42501":
                raise BrokerSupervisorError(
                    "database principal is not authorized for supervisor cleanup reads"
                ) from None
            raise
        return _parse_queue(raw)
