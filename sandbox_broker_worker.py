"""Worker-only client for the broker's restricted PostgreSQL procedures.

This client never issues direct table SQL. Its pool must connect as a login
that inherits sandbox_broker_worker; tenant admission uses a separate client.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from datetime import datetime
from typing import Any

from sandbox_broker_postgres import (
    BrokerCancellationRequested,
    BrokerLeaseLost,
    BrokerPersistenceError,
    BrokerRevisionConflict,
    _record_from_row,
)
from sandbox_broker_protocol import SandboxJobError, transition_job


_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


def _json_object(value: Any, *, expected_fields: set[str], label: str) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            raise BrokerPersistenceError(f"{label} response is malformed") from None
    if type(value) is not dict or set(value) != expected_fields:
        raise BrokerPersistenceError(f"{label} response fields are invalid")
    return value



def _aware_timestamp(value: Any, *, label: str) -> datetime:
    if type(value) is not str:
        raise BrokerPersistenceError(f"{label} timestamp is invalid")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise BrokerPersistenceError(f"{label} timestamp is invalid") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise BrokerPersistenceError(f"{label} timestamp must include a timezone")
    return parsed


def _validate_lease_window(expires_at: Any, deadline_at: Any, *, label: str) -> None:
    expires = _aware_timestamp(expires_at, label=f"{label} expiry")
    deadline = _aware_timestamp(deadline_at, label=f"{label} deadline")
    if deadline < expires:
        raise BrokerPersistenceError(f"{label} lease deadline precedes expiry")


class PostgresBrokerWorkerClient:
    """Claim jobs and heartbeat leases through SECURITY DEFINER procedures."""

    def __init__(self, pool: Any, *, worker_id: str):
        if pool is None or not callable(getattr(pool, "acquire", None)):
            raise TypeError("an asyncpg-compatible pool is required")
        if type(worker_id) is not str or not _SAFE_ID.fullmatch(worker_id):
            raise ValueError("worker_id must be a safe bounded identifier")
        self._pool = pool
        self._worker_id = worker_id

    async def claim_next(self, *, lease_seconds: int = 60) -> dict[str, Any] | None:
        if type(lease_seconds) is not int or not 10 <= lease_seconds <= 900:
            raise ValueError("lease_seconds must be between 10 and 900")

        lease_token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(lease_token.encode("ascii")).hexdigest()
        async with self._pool.acquire() as connection:
            raw = await connection.fetchval(
                "SELECT public.sandbox_broker_claim_next($1, $2, $3)",
                self._worker_id,
                token_hash,
                lease_seconds,
            )
        if raw is None:
            return None

        payload = _json_object(
            raw,
            expected_fields={
                "record", "cancel_requested", "attempt_count",
                "lease_expires_at", "lease_deadline_at",
            },
            label="worker claim",
        )
        record = _record_from_row({"record": payload["record"]})
        if (
            type(payload["cancel_requested"]) is not bool
            or type(payload["attempt_count"]) is not int
            or not 1 <= payload["attempt_count"] <= 3
        ):
            raise BrokerPersistenceError("worker claim response values are invalid")
        _validate_lease_window(
            payload["lease_expires_at"], payload["lease_deadline_at"],
            label="worker claim",
        )

        return {
            "record": record,
            "worker_id": self._worker_id,
            "lease_token": lease_token,
            "lease_seconds": lease_seconds,
            "cancel_requested": payload["cancel_requested"],
            "attempt_count": payload["attempt_count"],
            "lease_expires_at": payload["lease_expires_at"],
            "lease_deadline_at": payload["lease_deadline_at"],
        }

    async def transition(
        self,
        *,
        record: dict[str, Any],
        lease_token: str,
        next_state: str,
        expected_revision: int,
        outcome_candidate: str | None = None,
    ) -> dict[str, Any]:
        """Advance one leased job or hand it to independently verified cleanup."""
        if type(record) is not dict:
            raise ValueError("record must be a broker job object")
        if type(lease_token) is not str or not lease_token or len(lease_token) > 256:
            raise ValueError("lease_token must be a non-empty bounded string")
        if outcome_candidate is not None and type(outcome_candidate) is not str:
            raise ValueError("outcome_candidate must be a string or None")

        try:
            expected_record = transition_job(
                record, next_state, expected_revision=expected_revision
            )
        except SandboxJobError as exc:
            if "stale job revision" in str(exc):
                raise BrokerRevisionConflict("broker job revision is stale") from None
            raise BrokerPersistenceError("worker transition violates broker protocol") from None

        if next_state == "CLEANUP_PENDING":
            if outcome_candidate not in {
                "FAIL", "CANNOT_VERIFY", "INFRA_ERROR", "TIMEOUT", "CANCELLED"
            }:
                raise BrokerPersistenceError(
                    "cleanup handoff requires a non-PASS terminal outcome candidate"
                )
        elif outcome_candidate is not None:
            raise BrokerPersistenceError(
                "outcome candidate is only valid for cleanup handoff"
            )

        token_hash = hashlib.sha256(lease_token.encode("utf-8")).hexdigest()
        try:
            async with self._pool.acquire() as connection:
                raw = await connection.fetchval(
                    "SELECT public.sandbox_broker_worker_transition($1, $2, $3, $4, $5, $6)",
                    record.get("job_id"),
                    self._worker_id,
                    token_hash,
                    expected_revision,
                    next_state,
                    outcome_candidate,
                )
        except Exception as exc:
            sqlstate = getattr(exc, "sqlstate", None)
            if sqlstate == "40001":
                raise BrokerRevisionConflict("broker job revision is stale") from None
            if sqlstate == "55000":
                raise BrokerCancellationRequested(
                    "job cancellation must be acknowledged through cleanup handoff"
                ) from None
            if sqlstate == "22023":
                raise BrokerPersistenceError(
                    "worker transition violates broker policy"
                ) from None
            raise
        if raw is None:
            raise BrokerLeaseLost("worker lease is no longer valid")
        result = _json_object(
            raw,
            expected_fields=set(expected_record),
            label="worker transition",
        )
        if result != expected_record:
            raise BrokerPersistenceError(
                "database transition result does not match the protocol transition"
            )
        return result

    async def heartbeat(
        self,
        *,
        job_id: str,
        lease_token: str,
        lease_seconds: int = 60,
    ) -> dict[str, Any]:
        if type(job_id) is not str or not _SAFE_ID.fullmatch(job_id):
            raise ValueError("job_id must be a safe bounded identifier")
        if type(lease_token) is not str or not lease_token or len(lease_token) > 256:
            raise ValueError("lease_token must be a non-empty bounded string")
        if type(lease_seconds) is not int or not 10 <= lease_seconds <= 900:
            raise ValueError("lease_seconds must be between 10 and 900")

        token_hash = hashlib.sha256(lease_token.encode("utf-8")).hexdigest()
        async with self._pool.acquire() as connection:
            raw = await connection.fetchval(
                "SELECT public.sandbox_broker_heartbeat($1, $2, $3, $4)",
                job_id,
                self._worker_id,
                token_hash,
                lease_seconds,
            )
        if raw is None:
            raise BrokerLeaseLost("worker lease is no longer valid")

        payload = _json_object(
            raw,
            expected_fields={
                "lease_expires_at", "lease_deadline_at",
                "cancel_requested", "cancellation_deadline_at",
            },
            label="worker heartbeat",
        )
        if type(payload["cancel_requested"]) is not bool:
            raise BrokerPersistenceError("worker heartbeat response values are invalid")
        _validate_lease_window(
            payload["lease_expires_at"], payload["lease_deadline_at"],
            label="worker heartbeat",
        )
        if payload["cancellation_deadline_at"] is not None:
            _aware_timestamp(
                payload["cancellation_deadline_at"],
                label="worker heartbeat cancellation deadline",
            )
        return payload


    async def get_own_job(self, *, job_id: str) -> dict[str, Any] | None:
        """Read only the job bound to this database login's tenant.

        Tenant identity is derived inside sandbox_broker_get_own_job from
        session_user; the caller cannot supply or override a tenant ID.
        """
        if type(job_id) is not str or not _SAFE_ID.fullmatch(job_id):
            raise ValueError("job_id must be a safe bounded identifier")
        async with self._pool.acquire() as connection:
            raw = await connection.fetchval(
                "SELECT public.sandbox_broker_get_own_job($1)",
                job_id,
            )
        if raw is None:
            return None
        record = _record_from_row({"record": raw})
        if record["job_id"] != job_id:
            raise BrokerPersistenceError(
                "tenant-scoped read returned a different broker job"
            )
        return record
