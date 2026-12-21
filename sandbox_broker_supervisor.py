"""Restricted supervisor client for cleanup queue reads and atomic task claims.

The pool must authenticate as a login that inherits sandbox_broker_supervisor.
Claims coordinate supervisors only; they do not finalize jobs, release quota,
or prove that a provider resource has been terminated.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from datetime import datetime, timezone
from typing import Any

from sandbox_provider_cleanup import ProviderObservation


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
        if parsed_timestamp.tzinfo is None or parsed_timestamp.utcoffset() is None:
            raise BrokerSupervisorError("cleanup queue timestamp must include a timezone")
        parsed.append({
            "job_id": job_id,
            "tenant_id": tenant_id,
            "outcome_candidate": candidate,
            "revision": revision,
            "updated_at": updated_at,
        })
    return parsed


def _parse_cleanup_resource(raw: Any) -> dict[str, Any]:
    """Validate the exact provider resource identity returned to a supervisor."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            raise BrokerSupervisorError("cleanup resource response is malformed") from None
    expected = {
        "resource_key", "job_id", "provider", "account_scope", "resource_id",
        "idempotency_key", "lifecycle_state", "revision", "created_at",
        "updated_at", "last_verified_at",
    }
    if type(raw) is not dict or set(raw) != expected:
        raise BrokerSupervisorError("cleanup resource response fields are invalid")

    patterns = {
        "resource_key": r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}",
        "job_id": r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}",
        "provider": r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}",
        "account_scope": r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}",
        "resource_id": r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}",
        "idempotency_key": r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}",
    }
    for field, pattern in patterns.items():
        value = raw[field]
        if type(value) is not str or not re.fullmatch(pattern, value):
            raise BrokerSupervisorError(f"cleanup resource {field} is invalid")
    if type(raw["lifecycle_state"]) is not str or raw["lifecycle_state"] not in {
        "ACTIVE", "TERMINATION_REQUESTED", "TERMINATED_CONFIRMED",
        "ABSENT_CONFIRMED", "UNKNOWN",
    }:
        raise BrokerSupervisorError("cleanup resource lifecycle state is invalid")
    if type(raw["revision"]) is not int or raw["revision"] < 0:
        raise BrokerSupervisorError("cleanup resource revision is invalid")

    for field in ("created_at", "updated_at"):
        value = raw[field]
        if type(value) is not str:
            raise BrokerSupervisorError(f"cleanup resource {field} is invalid")
        try:
            parsed = datetime.fromisoformat(
                value[:-1] + "+00:00" if value.endswith("Z") else value
            )
        except ValueError:
            raise BrokerSupervisorError(f"cleanup resource {field} is malformed") from None
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise BrokerSupervisorError(f"cleanup resource {field} must include a timezone")

    last_verified = raw["last_verified_at"]
    if last_verified is not None:
        if type(last_verified) is not str:
            raise BrokerSupervisorError("cleanup resource last_verified_at is invalid")
        try:
            parsed = datetime.fromisoformat(
                last_verified[:-1] + "+00:00"
                if last_verified.endswith("Z") else last_verified
            )
        except ValueError:
            raise BrokerSupervisorError(
                "cleanup resource last_verified_at is malformed"
            ) from None
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise BrokerSupervisorError(
                "cleanup resource last_verified_at must include a timezone"
            )
    return dict(raw)


def _parse_cleanup_claim(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            raise BrokerSupervisorError("cleanup claim response is malformed") from None
    expected = {
        "job_id", "tenant_id", "outcome_candidate", "revision",
        "cleanup_attempt_count", "cleanup_revision", "cleanup_lease_expires_at",
        "cleanup_lease_deadline_at",
    }
    if type(raw) is not dict or set(raw) != expected:
        raise BrokerSupervisorError("cleanup claim response fields are invalid")
    if type(raw["job_id"]) is not str or not _SAFE_ID.fullmatch(raw["job_id"]):
        raise BrokerSupervisorError("cleanup claim job ID is invalid")
    if type(raw["tenant_id"]) is not str or not _SAFE_ID.fullmatch(raw["tenant_id"]):
        raise BrokerSupervisorError("cleanup claim tenant ID is invalid")
    if type(raw["outcome_candidate"]) is not str or raw["outcome_candidate"] not in _OUTCOME_CANDIDATES:
        raise BrokerSupervisorError("cleanup claim outcome candidate is invalid")
    for field in ("revision", "cleanup_attempt_count", "cleanup_revision"):
        if type(raw[field]) is not int or raw[field] < 0:
            raise BrokerSupervisorError("cleanup claim counters are invalid")
    if raw["cleanup_attempt_count"] < 1 or raw["cleanup_revision"] < 1:
        raise BrokerSupervisorError("cleanup claim counters must advance")
    expiry = raw["cleanup_lease_expires_at"]
    if type(expiry) is not str:
        raise BrokerSupervisorError("cleanup claim expiry is invalid")
    try:
        parsed_expiry = datetime.fromisoformat(
            expiry[:-1] + "+00:00" if expiry.endswith("Z") else expiry
        )
    except ValueError:
        raise BrokerSupervisorError("cleanup claim expiry is malformed") from None
    if parsed_expiry.tzinfo is None or parsed_expiry.utcoffset() is None:
        raise BrokerSupervisorError("cleanup claim expiry must include a timezone")
    deadline = raw["cleanup_lease_deadline_at"]
    if type(deadline) is not str:
        raise BrokerSupervisorError("cleanup claim deadline is invalid")
    try:
        parsed_deadline = datetime.fromisoformat(
            deadline[:-1] + "+00:00" if deadline.endswith("Z") else deadline
        )
    except ValueError:
        raise BrokerSupervisorError("cleanup claim deadline is malformed") from None
    if parsed_deadline.tzinfo is None or parsed_deadline.utcoffset() is None:
        raise BrokerSupervisorError("cleanup claim deadline must include a timezone")
    if parsed_deadline < parsed_expiry:
        raise BrokerSupervisorError("cleanup claim deadline precedes lease expiry")
    return dict(raw)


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
            if cursor_timestamp.tzinfo is None or cursor_timestamp.utcoffset() is None:
                raise ValueError("after_updated_at must include a timezone")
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

    async def get_cleanup_resource(
        self,
        *,
        job_id: str,
        supervisor_id: str,
        lease_token: str,
        cleanup_revision: int,
    ) -> dict[str, Any]:
        """Read one exact resource only while this supervisor owns its live lease."""
        if type(job_id) is not str or not _SAFE_ID.fullmatch(job_id):
            raise ValueError("job_id must be a safe bounded identifier")
        if type(supervisor_id) is not str or not _SAFE_ID.fullmatch(supervisor_id):
            raise ValueError("supervisor_id must be a safe bounded identifier")
        if type(lease_token) is not str or not 32 <= len(lease_token) <= 128:
            raise ValueError("lease_token must be a bounded one-time token")
        if type(cleanup_revision) is not int or cleanup_revision < 1:
            raise ValueError("cleanup_revision must be a positive integer")
        token_hash = hashlib.sha256(lease_token.encode("utf-8")).hexdigest()
        try:
            async with self._pool.acquire() as connection:
                raw = await connection.fetchval(
                    "SELECT public.sandbox_broker_get_cleanup_resource($1, $2, $3, $4)",
                    job_id,
                    supervisor_id,
                    token_hash,
                    cleanup_revision,
                )
        except Exception as exc:
            if getattr(exc, "sqlstate", None) == "42501":
                raise BrokerSupervisorError(
                    "database principal is not authorized to read cleanup resources"
                ) from None
            raise
        resource = _parse_cleanup_resource(raw)
        if resource["job_id"] != job_id:
            raise BrokerSupervisorError(
                "cleanup resource response does not match the requested job"
            )
        return resource

    async def claim_next_cleanup(
        self, *, supervisor_id: str, lease_seconds: int = 60
    ) -> dict[str, Any] | None:
        """Atomically claim one due cleanup task; this is not provider proof."""
        if type(supervisor_id) is not str or not _SAFE_ID.fullmatch(supervisor_id):
            raise ValueError("supervisor_id must be a safe bounded identifier")
        if type(lease_seconds) is not int or not 10 <= lease_seconds <= 300:
            raise ValueError("lease_seconds must be an integer between 10 and 300")

        lease_token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(lease_token.encode("utf-8")).hexdigest()
        try:
            async with self._pool.acquire() as connection:
                raw = await connection.fetchval(
                    "SELECT public.sandbox_broker_claim_cleanup($1, $2, $3)",
                    supervisor_id,
                    token_hash,
                    lease_seconds,
                )
        except Exception as exc:
            if getattr(exc, "sqlstate", None) == "42501":
                raise BrokerSupervisorError(
                    "database principal is not authorized to claim cleanup tasks"
                ) from None
            raise

        claim = _parse_cleanup_claim(raw)
        if claim is None:
            return None
        claim["lease_token"] = lease_token
        return claim


    async def heartbeat_cleanup(
        self,
        *,
        job_id: str,
        supervisor_id: str,
        lease_token: str,
        cleanup_revision: int,
        lease_seconds: int = 60,
    ) -> bool:
        """Extend this live lease without exceeding its fixed attempt deadline."""
        if type(job_id) is not str or not _SAFE_ID.fullmatch(job_id):
            raise ValueError("job_id must be a safe bounded identifier")
        if type(supervisor_id) is not str or not _SAFE_ID.fullmatch(supervisor_id):
            raise ValueError("supervisor_id must be a safe bounded identifier")
        if type(lease_token) is not str or not 32 <= len(lease_token) <= 128:
            raise ValueError("lease_token must be a bounded one-time token")
        if type(cleanup_revision) is not int or cleanup_revision < 1:
            raise ValueError("cleanup_revision must be a positive integer")
        if type(lease_seconds) is not int or not 10 <= lease_seconds <= 300:
            raise ValueError("lease_seconds must be an integer between 10 and 300")

        token_hash = hashlib.sha256(lease_token.encode("utf-8")).hexdigest()
        try:
            async with self._pool.acquire() as connection:
                raw = await connection.fetchval(
                    "SELECT public.sandbox_broker_heartbeat_cleanup($1, $2, $3, $4, $5)",
                    job_id, supervisor_id, token_hash, cleanup_revision, lease_seconds,
                )
        except Exception as exc:
            if getattr(exc, "sqlstate", None) == "42501":
                raise BrokerSupervisorError(
                    "database principal is not authorized to heartbeat cleanup leases"
                ) from None
            raise
        if type(raw) is not bool:
            raise BrokerSupervisorError("cleanup heartbeat response must be boolean")
        return raw

    async def request_resource_termination(
        self,
        *,
        job_id: str,
        resource_key: str,
        expected_resource_revision: int,
        supervisor_id: str,
        lease_token: str,
        cleanup_revision: int,
    ) -> bool:
        """Record termination intent only while this supervisor owns a live cleanup lease."""
        if type(job_id) is not str or not _SAFE_ID.fullmatch(job_id):
            raise ValueError("job_id must be a safe bounded identifier")
        if type(resource_key) is not str or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}", resource_key
        ):
            raise ValueError("resource_key must be a safe bounded identifier")
        if type(expected_resource_revision) is not int or expected_resource_revision < 0:
            raise ValueError("expected_resource_revision must be a non-negative integer")
        if type(supervisor_id) is not str or not _SAFE_ID.fullmatch(supervisor_id):
            raise ValueError("supervisor_id must be a safe bounded identifier")
        if type(lease_token) is not str or not 32 <= len(lease_token) <= 128:
            raise ValueError("lease_token must be a bounded one-time token")
        if type(cleanup_revision) is not int or cleanup_revision < 1:
            raise ValueError("cleanup_revision must be a positive integer")

        token_hash = hashlib.sha256(lease_token.encode("utf-8")).hexdigest()
        try:
            async with self._pool.acquire() as connection:
                raw = await connection.fetchval(
                    "SELECT public.sandbox_broker_request_resource_termination($1, $2, $3, $4, $5, $6)",
                    job_id,
                    resource_key,
                    expected_resource_revision,
                    supervisor_id,
                    token_hash,
                    cleanup_revision,
                )
        except Exception as exc:
            if getattr(exc, "sqlstate", None) == "42501":
                raise BrokerSupervisorError(
                    "database principal is not authorized to request resource termination"
                ) from None
            raise
        if type(raw) is not bool:
            raise BrokerSupervisorError(
                "resource termination response must be boolean"
            )
        return raw

    async def record_provider_observation(
        self,
        *,
        resource_key: str,
        observation: ProviderObservation,
        provider_request_ref: str,
        response_digest: str,
        adapter_version: str,
        verification_policy_version: str,
        supervisor_id: str,
        lease_token: str,
        cleanup_revision: int,
    ) -> int:
        """Append one provider observation under the supervisor's live lease.

        The database rechecks the exact resource identity and lease. The
        response digest is evidence metadata, not a substitute for trusting
        the concrete provider adapter that produced the observation.
        """
        safe_reference = r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}"
        version_reference = r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}"
        for name, value in (
            ("resource_key", resource_key),
            ("provider_request_ref", provider_request_ref),
        ):
            if type(value) is not str or not re.fullmatch(safe_reference, value):
                raise ValueError(f"{name} must be a safe bounded reference")
        for name, value in (
            ("adapter_version", adapter_version),
            ("verification_policy_version", verification_policy_version),
        ):
            if type(value) is not str or not re.fullmatch(version_reference, value):
                raise ValueError(f"{name} must be a valid bounded version")
        if not isinstance(observation, ProviderObservation):
            raise ValueError("observation must be a ProviderObservation")
        if type(response_digest) is not str or not re.fullmatch(
            r"[0-9a-f]{64}", response_digest
        ):
            raise ValueError("response_digest must be a lowercase SHA-256 hex digest")
        if type(supervisor_id) is not str or not _SAFE_ID.fullmatch(supervisor_id):
            raise ValueError("supervisor_id must be a safe bounded identifier")
        if type(lease_token) is not str or not 32 <= len(lease_token) <= 128:
            raise ValueError("lease_token must be a bounded one-time token")
        if type(cleanup_revision) is not int or cleanup_revision < 1:
            raise ValueError("cleanup_revision must be a positive integer")

        token_hash = hashlib.sha256(lease_token.encode("utf-8")).hexdigest()
        try:
            async with self._pool.acquire() as connection:
                raw = await connection.fetchval(
                    "SELECT public.sandbox_broker_record_provider_observation("
                    "$1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15)",
                    resource_key,
                    observation.job_id,
                    observation.provider,
                    observation.account_scope,
                    observation.resource_id,
                    observation.status.value,
                    observation.observed_at.astimezone(timezone.utc),
                    observation.authoritative,
                    provider_request_ref,
                    response_digest,
                    adapter_version,
                    verification_policy_version,
                    supervisor_id,
                    token_hash,
                    cleanup_revision,
                )
        except Exception as exc:
            if getattr(exc, "sqlstate", None) == "42501":
                raise BrokerSupervisorError(
                    "database principal is not authorized to record provider observations"
                ) from None
            raise
        if type(raw) is not int or raw < 1:
            raise BrokerSupervisorError(
                "provider observation response must be a positive integer ID"
            )
        return raw

    async def schedule_cleanup_retry(
        self,
        *,
        job_id: str,
        supervisor_id: str,
        lease_token: str,
        cleanup_revision: int,
        retry_at: datetime,
        error_code: str,
    ) -> bool:
        """Release only this supervisor's live lease and schedule a bounded retry."""
        if type(job_id) is not str or not _SAFE_ID.fullmatch(job_id):
            raise ValueError("job_id must be a safe bounded identifier")
        if type(supervisor_id) is not str or not _SAFE_ID.fullmatch(supervisor_id):
            raise ValueError("supervisor_id must be a safe bounded identifier")
        if type(lease_token) is not str or not 32 <= len(lease_token) <= 128:
            raise ValueError("lease_token must be a bounded one-time token")
        if type(cleanup_revision) is not int or cleanup_revision < 1:
            raise ValueError("cleanup_revision must be a positive integer")
        if not isinstance(retry_at, datetime) or retry_at.tzinfo is None:
            raise ValueError("retry_at must be a timezone-aware datetime")
        if retry_at.utcoffset() != timezone.utc.utcoffset(retry_at):
            raise ValueError("retry_at must be expressed in UTC")
        if type(error_code) is not str or not re.fullmatch(
            r"[A-Z][A-Z0-9_]{0,63}", error_code
        ):
            raise ValueError("error_code must be a bounded uppercase code")

        token_hash = hashlib.sha256(lease_token.encode("utf-8")).hexdigest()
        try:
            async with self._pool.acquire() as connection:
                raw = await connection.fetchval(
                    "SELECT public.sandbox_broker_schedule_cleanup_retry($1, $2, $3, $4, $5, $6)",
                    job_id,
                    supervisor_id,
                    token_hash,
                    cleanup_revision,
                    retry_at.astimezone(timezone.utc),
                    error_code,
                )
        except Exception as exc:
            if getattr(exc, "sqlstate", None) == "42501":
                raise BrokerSupervisorError(
                    "database principal is not authorized to schedule cleanup retries"
                ) from None
            raise
        if type(raw) is not bool:
            raise BrokerSupervisorError("cleanup retry response must be boolean")
        return raw
