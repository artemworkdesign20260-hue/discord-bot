"""Restricted PostgreSQL client for the sandbox Provisioner.

This module only calls Provisioner-scoped SECURITY DEFINER procedures. It does
not call a cloud provider, create resources, or execute guest code.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from datetime import datetime
from typing import Any


_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SAFE_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$")
_SAFE_PROVIDER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SAFE_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")

_CLAIM_FIELDS = {
    "intent_key", "job_id", "tenant_id", "request_fingerprint", "provider",
    "account_scope", "idempotency_key", "resource_profile_version",
    "policy_version", "lifecycle_state", "reconciliation_required", "cancel_requested",
    "revision", "attempt_count", "lease_expires_at", "lease_deadline_at",
}
_INTENT_FIELDS = {
    "intent_key", "job_id", "tenant_id", "request_fingerprint", "provider",
    "account_scope", "idempotency_key", "resource_profile_version",
    "policy_version", "lifecycle_state", "revision", "created_at",
    "updated_at", "attempt_count", "attempt_limit", "next_attempt_at",
    "lease_owner", "lease_token_hash", "lease_expires_at",
    "lease_deadline_at", "last_attempt_at", "last_error_code",
    "manual_review_required", "cancel_requested", "job_state",
}
_RETRY_FIELDS = {
    "job_id", "intent_key", "revision", "next_attempt_at",
    "manual_review_required", "lifecycle_state", "last_error_code",
}


class BrokerProvisionerError(RuntimeError):
    """Raised when the restricted Provisioner persistence boundary fails."""


def _json_object(raw: Any, *, expected: set[str], label: str) -> dict[str, Any]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            raise BrokerProvisionerError(f"{label} response is malformed") from None
    if type(raw) is not dict or set(raw) != expected:
        raise BrokerProvisionerError(f"{label} response fields are invalid")
    return dict(raw)


def _timestamp(value: Any, label: str, *, nullable: bool = False) -> None:
    if value is None and nullable:
        return
    if type(value) is not str:
        raise BrokerProvisionerError(f"{label} must be a timezone-aware timestamp")
    try:
        parsed = datetime.fromisoformat(
            value[:-1] + "+00:00" if value.endswith("Z") else value
        )
    except ValueError:
        raise BrokerProvisionerError(f"{label} timestamp is malformed") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise BrokerProvisionerError(f"{label} timestamp must include a timezone")


def _safe(value: Any, pattern: re.Pattern[str], label: str) -> None:
    if type(value) is not str or not pattern.fullmatch(value):
        raise BrokerProvisionerError(f"{label} is invalid")


def _hash_token(token: str) -> str:
    if type(token) is not str or not 32 <= len(token) <= 128:
        raise ValueError("lease_token must be a bounded one-time token")
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _decode_claim(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    item = _json_object(raw, expected=_CLAIM_FIELDS, label="provisioner claim")
    for field, pattern in (
        ("intent_key", _SAFE_KEY), ("job_id", _SAFE_ID),
        ("tenant_id", _SAFE_ID), ("provider", _SAFE_PROVIDER),
        ("account_scope", _SAFE_KEY), ("idempotency_key", _SAFE_KEY),
        ("resource_profile_version", _SAFE_VERSION),
        ("policy_version", _SAFE_VERSION),
    ):
        _safe(item[field], pattern, field)
    if type(item["request_fingerprint"]) is not str or not _SHA256.fullmatch(item["request_fingerprint"].strip()):
        raise BrokerProvisionerError("claim request fingerprint is invalid")
    item["request_fingerprint"] = item["request_fingerprint"].strip()
    if type(item["lifecycle_state"]) is not str or item["lifecycle_state"] not in {"INTENT_RECORDED", "CREATE_REQUESTED"}:
        raise BrokerProvisionerError("claim lifecycle state is invalid")
    if type(item["reconciliation_required"]) is not bool:
        raise BrokerProvisionerError("claim reconciliation flag is invalid")
    if type(item["cancel_requested"]) is not bool:
        raise BrokerProvisionerError("claim cancellation snapshot is invalid")
    if item["reconciliation_required"] != (item["lifecycle_state"] == "CREATE_REQUESTED"):
        raise BrokerProvisionerError("claim reconciliation flag conflicts with lifecycle")
    if type(item["revision"]) is not int or item["revision"] < 1:
        raise BrokerProvisionerError("claim revision is invalid")
    if type(item["attempt_count"]) is not int or item["attempt_count"] < 1:
        raise BrokerProvisionerError("claim attempt count is invalid")
    _timestamp(item["lease_expires_at"], "claim lease expiry")
    _timestamp(item["lease_deadline_at"], "claim lease deadline")
    if datetime.fromisoformat(item["lease_deadline_at"].replace("Z", "+00:00")) < datetime.fromisoformat(item["lease_expires_at"].replace("Z", "+00:00")):
        raise BrokerProvisionerError("claim lease deadline precedes expiry")
    return item


class PostgresBrokerProvisionerClient:
    """Call only the restricted procedures granted to sandbox_broker_provisioner."""

    def __init__(self, pool: Any, *, provisioner_id: str):
        if pool is None or not callable(getattr(pool, "acquire", None)):
            raise TypeError("an asyncpg-compatible pool is required")
        if type(provisioner_id) is not str or not _SAFE_ID.fullmatch(provisioner_id):
            raise ValueError("provisioner_id must be a safe bounded identifier")
        self._pool = pool
        self._provisioner_id = provisioner_id

    async def _fetchval(self, query: str, *args: Any) -> Any:
        try:
            async with self._pool.acquire() as connection:
                return await connection.fetchval(query, *args)
        except Exception as exc:
            if getattr(exc, "sqlstate", None) == "42501":
                raise BrokerProvisionerError(
                    "database principal is not authorized for Provisioner operations"
                ) from None
            raise

    async def record_intent(
        self, *, intent_key: str, job_id: str, provider: str,
        account_scope: str, idempotency_key: str,
        resource_profile_version: str, policy_version: str,
    ) -> str:
        _safe(intent_key, _SAFE_KEY, "intent_key")
        _safe(job_id, _SAFE_ID, "job_id")
        _safe(provider, _SAFE_PROVIDER, "provider")
        _safe(account_scope, _SAFE_KEY, "account_scope")
        _safe(idempotency_key, _SAFE_KEY, "idempotency_key")
        _safe(resource_profile_version, _SAFE_VERSION, "resource_profile_version")
        _safe(policy_version, _SAFE_VERSION, "policy_version")
        raw = await self._fetchval(
            "SELECT public.sandbox_broker_record_provisioning_intent($1, $2, $3, $4, $5, $6, $7)",
            intent_key, job_id, provider, account_scope, idempotency_key,
            resource_profile_version, policy_version,
        )
        if raw != intent_key:
            raise BrokerProvisionerError("database returned a different intent key")
        return raw

    async def claim_next(self, *, lease_seconds: int = 60) -> dict[str, Any] | None:
        if type(lease_seconds) is not int or not 10 <= lease_seconds <= 300:
            raise ValueError("lease_seconds must be an integer between 10 and 300")
        lease_token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(lease_token.encode("ascii")).hexdigest()
        raw = await self._fetchval(
            "SELECT public.sandbox_broker_claim_provisioning_intent($1, $2, $3)",
            self._provisioner_id, token_hash, lease_seconds,
        )
        claim = _decode_claim(raw)
        if claim is None:
            return None
        claim["provisioner_id"] = self._provisioner_id
        claim["lease_token"] = lease_token
        return claim

    async def get_owned_intent(
        self, *, job_id: str, lease_token: str, expected_revision: int,
    ) -> dict[str, Any]:
        _safe(job_id, _SAFE_ID, "job_id")
        token_hash = _hash_token(lease_token)
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError("expected_revision must be a positive integer")
        raw = await self._fetchval(
            "SELECT public.sandbox_broker_get_provisioning_intent($1)", job_id,
        )
        item = _json_object(raw, expected=_INTENT_FIELDS, label="provisioning intent")
        for field, pattern in (
            ("intent_key", _SAFE_KEY), ("job_id", _SAFE_ID),
            ("tenant_id", _SAFE_ID), ("provider", _SAFE_PROVIDER),
            ("account_scope", _SAFE_KEY), ("idempotency_key", _SAFE_KEY),
            ("resource_profile_version", _SAFE_VERSION),
            ("policy_version", _SAFE_VERSION),
        ):
            _safe(item[field], pattern, field)
        if item["job_id"] != job_id:
            raise BrokerProvisionerError("intent response belongs to another job")
        if item["lease_owner"] != self._provisioner_id or type(item["lease_token_hash"]) is not str or not hmac.compare_digest(item["lease_token_hash"].strip(), token_hash):
            raise BrokerProvisionerError("intent is not owned by this live Provisioner token")
        if item["revision"] != expected_revision or type(item["revision"]) is not int:
            raise BrokerProvisionerError("intent revision does not match the current claim")
        if item["job_state"] != "STARTING" or type(item["cancel_requested"]) is not bool:
            raise BrokerProvisionerError("intent job state is invalid")
        if type(item["manual_review_required"]) is not bool or item["manual_review_required"]:
            raise BrokerProvisionerError("intent is marked for manual review")
        if type(item["lifecycle_state"]) is not str or item["lifecycle_state"] not in {"INTENT_RECORDED", "CREATE_REQUESTED"}:
            raise BrokerProvisionerError("intent lifecycle state is invalid")
        if type(item["request_fingerprint"]) is not str or not _SHA256.fullmatch(item["request_fingerprint"].strip()):
            raise BrokerProvisionerError("intent request fingerprint is invalid")
        item["request_fingerprint"] = item["request_fingerprint"].strip()
        for field in ("created_at", "updated_at", "next_attempt_at", "lease_expires_at", "lease_deadline_at"):
            _timestamp(item[field], field)
        _timestamp(item["last_attempt_at"], "last_attempt_at", nullable=True)
        if type(item["attempt_count"]) is not int or item["attempt_count"] < 1:
            raise BrokerProvisionerError("intent attempt count is invalid")
        if type(item["attempt_limit"]) is not int or not 1 <= item["attempt_limit"] <= 50:
            raise BrokerProvisionerError("intent attempt limit is invalid")
        if item["attempt_count"] > item["attempt_limit"]:
            raise BrokerProvisionerError("intent attempt count exceeds its limit")
        expiry = datetime.fromisoformat(item["lease_expires_at"].replace("Z", "+00:00"))
        deadline = datetime.fromisoformat(item["lease_deadline_at"].replace("Z", "+00:00"))
        if deadline < expiry:
            raise BrokerProvisionerError("intent lease deadline precedes expiry")
        if item["last_error_code"] is not None and (
            type(item["last_error_code"]) is not str
            or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", item["last_error_code"])
        ):
            raise BrokerProvisionerError("intent last error code is invalid")
        # Never return the database's token hash to higher-level runtime code.
        item.pop("lease_token_hash")
        return item

    async def heartbeat(
        self, *, job_id: str, lease_token: str, expected_revision: int,
        lease_seconds: int = 60,
    ) -> bool:
        _safe(job_id, _SAFE_ID, "job_id")
        token_hash = _hash_token(lease_token)
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError("expected_revision must be a positive integer")
        if type(lease_seconds) is not int or not 10 <= lease_seconds <= 300:
            raise ValueError("lease_seconds must be an integer between 10 and 300")
        raw = await self._fetchval(
            "SELECT public.sandbox_broker_heartbeat_provisioning($1, $2, $3, $4, $5)",
            job_id, self._provisioner_id, token_hash, expected_revision, lease_seconds,
        )
        if type(raw) is not bool:
            raise BrokerProvisionerError("heartbeat response must be boolean")
        return raw

    async def mark_create_requested(
        self, *, job_id: str, intent_key: str, lease_token: str,
        expected_revision: int,
    ) -> int:
        _safe(job_id, _SAFE_ID, "job_id")
        _safe(intent_key, _SAFE_KEY, "intent_key")
        token_hash = _hash_token(lease_token)
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError("expected_revision must be a positive integer")
        raw = await self._fetchval(
            "SELECT public.sandbox_broker_mark_create_requested($1, $2, $3, $4, $5)",
            job_id, intent_key, self._provisioner_id, token_hash, expected_revision,
        )
        if type(raw) is not int or raw != expected_revision + 1:
            raise BrokerProvisionerError("create-request revision did not advance exactly once")
        return raw

    async def register_resource(
        self, *, resource_key: str, job_id: str, provider: str,
        account_scope: str, resource_id: str, idempotency_key: str,
        lease_token: str, expected_revision: int,
    ) -> str:
        for name, value, pattern in (
            ("resource_key", resource_key, _SAFE_KEY),
            ("job_id", job_id, _SAFE_ID), ("provider", provider, _SAFE_PROVIDER),
            ("account_scope", account_scope, _SAFE_KEY),
            ("resource_id", resource_id, _SAFE_KEY),
            ("idempotency_key", idempotency_key, _SAFE_KEY),
        ):
            _safe(value, pattern, name)
        token_hash = _hash_token(lease_token)
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError("expected_revision must be a positive integer")
        raw = await self._fetchval(
            "SELECT public.sandbox_broker_register_resource($1, $2, $3, $4, $5, $6, $7, $8, $9)",
            resource_key, job_id, provider, account_scope, resource_id,
            idempotency_key, self._provisioner_id, token_hash, expected_revision,
        )
        if raw != resource_key:
            raise BrokerProvisionerError("database registered a different resource key")
        return raw

    async def schedule_retry(
        self, *, job_id: str, lease_token: str, expected_revision: int,
        retry_delay_seconds: int, error_code: str,
        require_manual_review: bool = False,
    ) -> dict[str, Any]:
        _safe(job_id, _SAFE_ID, "job_id")
        token_hash = _hash_token(lease_token)
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError("expected_revision must be a positive integer")
        if type(retry_delay_seconds) is not int or not 1 <= retry_delay_seconds <= 900:
            raise ValueError("retry_delay_seconds must be between 1 and 900")
        if type(error_code) is not str or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", error_code):
            raise ValueError("error_code must be a sanitized uppercase code")
        if type(require_manual_review) is not bool:
            raise ValueError("require_manual_review must be a boolean")
        raw = await self._fetchval(
            "SELECT public.sandbox_broker_schedule_provisioning_retry($1, $2, $3, $4, $5, $6, $7)",
            job_id, self._provisioner_id, token_hash, expected_revision,
            retry_delay_seconds, error_code, require_manual_review,
        )
        result = _json_object(raw, expected=_RETRY_FIELDS, label="provisioner retry")
        if result["job_id"] != job_id or type(result["revision"]) is not int or result["revision"] != expected_revision + 1:
            raise BrokerProvisionerError("retry response identity or revision is invalid")
        if type(result["manual_review_required"]) is not bool:
            raise BrokerProvisionerError("retry manual-review flag is invalid")
        if result["intent_key"] == "" or type(result["intent_key"]) is not str or not _SAFE_KEY.fullmatch(result["intent_key"]):
            raise BrokerProvisionerError("retry intent key is invalid")
        if type(result["lifecycle_state"]) is not str or result["lifecycle_state"] not in {"INTENT_RECORDED", "CREATE_REQUESTED"}:
            raise BrokerProvisionerError("retry lifecycle state is invalid")
        if result["last_error_code"] != error_code:
            raise BrokerProvisionerError("retry error code does not match the request")
        _timestamp(result["next_attempt_at"], "next_attempt_at")
        return result
