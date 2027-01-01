"""Strict, secret-free provider resource evidence schemas.

These validators check message shape and cross-field binding only. They do
NOT authenticate a provider response or prove that a resource was destroyed.
Only a trusted provider adapter may construct receipts after an authenticated
read-after-write check against the provider's authoritative API.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

_SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_PROVIDER = re.compile(r"^[a-z][a-z0-9-]{1,31}$")
_RESOURCE_TYPE = re.compile(r"^[a-z][a-z0-9._-]{0,63}$")
_TIMESTAMP = re.compile(r"^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}(?:\\.\\d{1,6})?(?:Z|[+-]\\d{2}:\\d{2})$")
_STATES = frozenset({"PRESENT", "ABSENT", "DELETING", "UNKNOWN"})
_RECEIPT_FIELDS = {
    "provider", "account_scope", "resource_type", "resource_id", "create_operation_id",
    "destroy_operation_id", "job_id", "tenant_id", "attempt_number",
    "artifact_sha256", "observed_state", "observed_at",
    "adapter_verification_id",
}


def _safe(value: object, field: str) -> str:
    if not isinstance(value, str) or not _SAFE.fullmatch(value):
        raise ValueError(f"provider evidence {field} is invalid")
    return value


@dataclass(frozen=True, slots=True)
class ProviderResourceIdentity:
    provider: str
    account_scope: str
    resource_type: str
    resource_id: str
    create_operation_id: str
    job_id: str
    tenant_id: str
    attempt_number: int
    artifact_sha256: str

    @classmethod
    def from_mapping(cls, value: dict) -> "ProviderResourceIdentity":
        fields = {
            "provider", "account_scope", "resource_type", "resource_id", "create_operation_id",
            "job_id", "tenant_id", "attempt_number", "artifact_sha256",
        }
        if not isinstance(value, dict) or set(value) != fields:
            raise ValueError("provider resource identity has missing or unsupported fields")
        if not isinstance(value["provider"], str) or not _PROVIDER.fullmatch(value["provider"]):
            raise ValueError("provider resource identity provider is invalid")
        if not isinstance(value["resource_type"], str) or not _RESOURCE_TYPE.fullmatch(value["resource_type"]):
            raise ValueError("provider resource identity resource type is invalid")
        if type(value["attempt_number"]) is not int or value["attempt_number"] < 1:
            raise ValueError("provider resource identity attempt number is invalid")
        if not isinstance(value["artifact_sha256"], str) or not _SHA256.fullmatch(value["artifact_sha256"]):
            raise ValueError("provider resource identity artifact digest is invalid")
        return cls(
            provider=value["provider"],
            account_scope=_safe(value["account_scope"], "account scope"),
            resource_type=value["resource_type"],
            resource_id=_safe(value["resource_id"], "resource id"),
            create_operation_id=_safe(value["create_operation_id"], "create operation id"),
            job_id=_safe(value["job_id"], "job id"),
            tenant_id=_safe(value["tenant_id"], "tenant id"),
            attempt_number=value["attempt_number"],
            artifact_sha256=value["artifact_sha256"],
        )

    def to_mapping(self) -> dict:
        return {
            "provider": self.provider,
            "account_scope": self.account_scope,
            "resource_type": self.resource_type,
            "resource_id": self.resource_id,
            "create_operation_id": self.create_operation_id,
            "job_id": self.job_id,
            "tenant_id": self.tenant_id,
            "attempt_number": self.attempt_number,
            "artifact_sha256": self.artifact_sha256,
        }


@dataclass(frozen=True, slots=True)
class ProviderDestroyReceipt:
    provider: str
    account_scope: str
    resource_type: str
    resource_id: str
    create_operation_id: str
    destroy_operation_id: str
    job_id: str
    tenant_id: str
    attempt_number: int
    artifact_sha256: str
    observed_state: str
    observed_at: str
    adapter_verification_id: str

    @classmethod
    def from_mapping(
        cls, value: dict, *, expected: ProviderResourceIdentity
    ) -> "ProviderDestroyReceipt":
        if not isinstance(value, dict) or set(value) != _RECEIPT_FIELDS:
            raise ValueError("provider destroy receipt has missing or unsupported fields")
        if not isinstance(expected, ProviderResourceIdentity):
            raise ValueError("expected provider resource identity is required")
        identity = ProviderResourceIdentity.from_mapping({
            key: value[key] for key in (
                "provider", "account_scope", "resource_type", "resource_id", "create_operation_id",
                "job_id", "tenant_id", "attempt_number", "artifact_sha256",
            )
        })
        # Dataclass constructors are public, so re-validate the expected
        # identity instead of trusting that it came through from_mapping().
        try:
            expected_identity = ProviderResourceIdentity.from_mapping(expected.to_mapping())
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError("expected provider resource identity is invalid") from exc
        if identity != expected_identity:
            raise ValueError("provider destroy receipt does not match the exact job resource identity")
        if not isinstance(value["destroy_operation_id"], str) or not _SAFE.fullmatch(value["destroy_operation_id"]):
            raise ValueError("provider destroy operation id is invalid")
        if value["destroy_operation_id"] == identity.create_operation_id:
            raise ValueError("provider destroy operation id must differ from the create operation id")
        if not isinstance(value["observed_state"], str) or value["observed_state"] not in _STATES:
            raise ValueError("provider destroy observed state is invalid")
        if (
            not isinstance(value["observed_at"], str)
            or len(value["observed_at"]) > 32
            or not _TIMESTAMP.fullmatch(value["observed_at"])
        ):
            raise ValueError("provider destroy observation time is invalid")
        try:
            observed = datetime.fromisoformat(value["observed_at"].replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("provider destroy observation time is invalid") from exc
        if observed.tzinfo is None or observed.utcoffset() is None:
            raise ValueError("provider destroy observation time must include a timezone")
        if not isinstance(value["adapter_verification_id"], str) or not _SAFE.fullmatch(value["adapter_verification_id"]):
            raise ValueError("provider adapter verification id is invalid")
        return cls(**dict(value))

    def to_mapping(self) -> dict:
        return {field: getattr(self, field) for field in _RECEIPT_FIELDS}


def receipt_confirms_absence(receipt: ProviderDestroyReceipt) -> bool:
    """Return validated structural absence only; this does not authenticate provenance."""
    if not isinstance(receipt, ProviderDestroyReceipt):
        return False
    try:
        expected = ProviderResourceIdentity.from_mapping({
            "provider": receipt.provider,
            "account_scope": receipt.account_scope,
            "resource_type": receipt.resource_type,
            "resource_id": receipt.resource_id,
            "create_operation_id": receipt.create_operation_id,
            "job_id": receipt.job_id,
            "tenant_id": receipt.tenant_id,
            "attempt_number": receipt.attempt_number,
            "artifact_sha256": receipt.artifact_sha256,
        })
        validated = ProviderDestroyReceipt.from_mapping(
            receipt.to_mapping(), expected=expected
        )
    except (AttributeError, TypeError, ValueError):
        return False
    return validated.observed_state == "ABSENT"
