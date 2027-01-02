"""Cryptographic binding primitives for isolated QA Worker receipts.

This module verifies Ed25519 signatures and assignment/cleanup binding only.
It does not launch a Worker, establish isolation, or authenticate a cloud
provider. PostgreSQL trust-registry and atomic replay adapters exist separately
and must be wired into the dedicated broker runtime. Publication remains
fail-closed until the Worker runtime, provider cleanup path, and complete
receipt-to-outcome integration are independently deployed and tested.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from datetime import datetime
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$")
_WORKER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")
_RECEIPT_ID = re.compile(r"^[A-Za-z0-9_-]{22,128}$")
_SIGNATURE = re.compile(r"^[A-Za-z0-9_-]{86}$")
_MAX_RECEIPT_LIFETIME_SECONDS = 300
_MAX_CLOCK_SKEW_SECONDS = 60

_WORKER_FIELDS = frozenset({
    "version", "issuer", "key_id", "job_id", "tenant_id", "attempt_count",
    "lease_revision", "artifact_sha256", "qa_profile", "runner_image_digest",
    "receipt_id", "issued_at", "expires_at", "status", "checks_passed",
    "health_check_passed", "test_report_sha256",
})
_PROVIDER_FIELDS = frozenset({
    "version", "issuer", "key_id", "job_id", "tenant_id", "attempt_count",
    "lease_revision", "artifact_sha256", "qa_profile", "runner_image_digest",
    "receipt_id", "issued_at", "expires_at", "worker_id", "resource_id", "isolation_status", "isolation_attestation_sha256", "cleanup_status",
})


class ReceiptVerificationError(ValueError):
    """Receipt is malformed, untrusted, stale, replayed, or not assignment-bound."""


class ReceiptTrustUnavailable(RuntimeError):
    """Trusted key registry or durable replay protection is unavailable."""


class ReceiptKeyRegistry(Protocol):
    async def lookup_public_key(self, issuer: str, key_id: str, purpose: str) -> bytes | None:
        """Return a raw 32-byte Ed25519 key from a trusted server-side registry."""


class ReceiptReplayStore(Protocol):
    async def consume_many(
        self,
        entries: tuple[tuple[str, str, str, str], ...],
        *,
        expires_at: int,
        now: int,
    ) -> bool:
        """Atomically consume all (purpose, issuer, key_id, receipt_id) tuples."""


@dataclass(frozen=True, slots=True)
class WorkerAssignment:
    job_id: str
    tenant_id: str
    attempt_count: int
    worker_id: str
    lease_revision: int
    artifact_sha256: str
    qa_profile: str
    runner_image_digest: str
    platform: str = "Discord"
    assigned_at: datetime | None = None
    lease_deadline_at: datetime | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.job_id, str) or not _ID.fullmatch(self.job_id)
            or not isinstance(self.tenant_id, str) or not _ID.fullmatch(self.tenant_id)
            or type(self.attempt_count) is not int or self.attempt_count < 1
            or not isinstance(self.worker_id, str) or not _WORKER_ID.fullmatch(self.worker_id)
            or type(self.lease_revision) is not int or self.lease_revision < 1
            or not isinstance(self.artifact_sha256, str) or not _SHA256.fullmatch(self.artifact_sha256)
            or self.qa_profile != "discord-offline-v1"
            or not isinstance(self.runner_image_digest, str) or not _SHA256.fullmatch(self.runner_image_digest)
            or self.platform != "Discord"
            or ((self.assigned_at is None) != (self.lease_deadline_at is None))
            or (
                self.assigned_at is not None
                and (
                    not isinstance(self.assigned_at, datetime)
                    or not isinstance(self.lease_deadline_at, datetime)
                    or self.assigned_at.tzinfo is None
                    or self.lease_deadline_at.tzinfo is None
                    or self.assigned_at.utcoffset() is None
                    or self.lease_deadline_at.utcoffset() is None
                    or self.assigned_at >= self.lease_deadline_at
                )
            )
        ):
            raise ValueError("Worker assignment identity is invalid.")


@dataclass(frozen=True, slots=True)
class VerifiedWorkerReceipt:
    """A cryptographically verified claim pair; not authoritative cleanup or publish authorization.

    ``status == "PASSED"`` reflects the Worker-signed test claim only. The
    provider receipt is currently an authenticated provider statement, not a
    verified read-after-delete observation bound to a persisted resource. Its
    timestamp is the Provider receipt's signed issuance time, not an observed
    deletion time or an independently measured absence time.
    Callers must never treat this object as proof of resource absence or as a
    final broker outcome.
    """

    assignment: WorkerAssignment
    status: str
    checks_passed: bool
    health_check_passed: bool
    test_report_sha256: str
    provider_resource_id: str
    provider_receipt_issued_at: int
    # Preserve the exact canonical signed material for a later durable audit
    # write. These are evidence bytes, not a second verification or publish grant.
    worker_payload_canonical_json: bytes
    worker_signature_bytes: bytes
    provider_payload_canonical_json: bytes
    provider_signature_bytes: bytes


def canonical_receipt_bytes(payload: Mapping) -> bytes:
    """Canonical JSON bytes signed by the Worker or provider key."""
    if not isinstance(payload, Mapping):
        raise ReceiptVerificationError("Receipt payload must be an object.")
    try:
        return json.dumps(
            dict(payload), sort_keys=True, separators=(",", ":"),
            ensure_ascii=True, allow_nan=False,
        ).encode("ascii")
    except (TypeError, ValueError, UnicodeEncodeError) as error:
        raise ReceiptVerificationError("Receipt payload is not canonical JSON data.") from error


def _signature_bytes(value: object) -> bytes:
    if not isinstance(value, str) or not _SIGNATURE.fullmatch(value):
        raise ReceiptVerificationError("Receipt signature encoding is invalid.")
    try:
        decoded = base64.urlsafe_b64decode(value + "==")
    except (ValueError, base64.binascii.Error) as error:
        raise ReceiptVerificationError("Receipt signature encoding is invalid.") from error
    if len(decoded) != 64 or base64.urlsafe_b64encode(decoded).decode("ascii").rstrip("=") != value:
        raise ReceiptVerificationError("Receipt signature encoding is invalid.")
    return decoded


async def _verify_signature(payload: Mapping, signature: object, issuer: str, key_id: str,
                             purpose: str, registry: ReceiptKeyRegistry) -> None:
    try:
        public_key = await registry.lookup_public_key(issuer, key_id, purpose)
    except Exception as error:
        raise ReceiptTrustUnavailable("Trusted receipt key lookup failed.") from error
    if not isinstance(public_key, bytes) or len(public_key) != 32:
        raise ReceiptTrustUnavailable("Trusted receipt key is missing or invalid.")
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(
            _signature_bytes(signature), canonical_receipt_bytes(payload)
        )
    except InvalidSignature as error:
        raise ReceiptVerificationError("Receipt signature verification failed.") from error
    except ValueError as error:
        raise ReceiptVerificationError("Receipt public key or signature is invalid.") from error


def _check_times(payload: Mapping, now: int) -> None:
    issued_at, expires_at = payload["issued_at"], payload["expires_at"]
    if (
        type(issued_at) is not int or type(expires_at) is not int
        or issued_at < 1 or expires_at <= issued_at
        or expires_at - issued_at > _MAX_RECEIPT_LIFETIME_SECONDS
        or issued_at > now + _MAX_CLOCK_SKEW_SECONDS
        or issued_at < now - _MAX_RECEIPT_LIFETIME_SECONDS - _MAX_CLOCK_SKEW_SECONDS
        or expires_at <= now
    ):
        raise ReceiptVerificationError("Receipt is expired or outside the allowed time window.")


def _check_common_binding(payload: Mapping, assignment: WorkerAssignment) -> None:
    expected = {
        "job_id": assignment.job_id,
        "tenant_id": assignment.tenant_id,
        "attempt_count": assignment.attempt_count,
        "lease_revision": assignment.lease_revision,
        "artifact_sha256": assignment.artifact_sha256,
        "qa_profile": assignment.qa_profile,
        "runner_image_digest": assignment.runner_image_digest,
    }
    for field, value in expected.items():
        if payload.get(field) != value or (
            field in {"attempt_count", "lease_revision"} and type(payload.get(field)) is not int
        ):
            raise ReceiptVerificationError(f"Receipt does not match assigned {field}.")



def _reject_duplicate_pairs(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ReceiptVerificationError("Receipt JSON contains a duplicate object key.")
        result[key] = value
    return result


def _reject_json_constant(value: str):
    raise ReceiptVerificationError("Receipt JSON contains a non-finite number.")


def parse_receipt_envelope(raw: bytes | str) -> Mapping:
    """Parse bounded UTF-8 JSON while rejecting duplicate keys and NaN/Infinity."""
    if isinstance(raw, bytes):
        if len(raw) > 16 * 1024:
            raise ReceiptVerificationError("Receipt envelope is too large.")
        try:
            raw = raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError as error:
            raise ReceiptVerificationError("Receipt envelope is not valid UTF-8.") from error
    elif isinstance(raw, str):
        try:
            if len(raw.encode("utf-8")) > 16 * 1024:
                raise ReceiptVerificationError("Receipt envelope is too large.")
        except UnicodeEncodeError as error:
            raise ReceiptVerificationError("Receipt envelope is not valid UTF-8.") from error
    else:
        raise ReceiptVerificationError("Receipt envelope must be UTF-8 JSON.")
    try:
        value = json.loads(
            raw, object_pairs_hook=_reject_duplicate_pairs,
            parse_constant=_reject_json_constant,
        )
    except ReceiptVerificationError:
        raise
    except RecursionError as error:
        # A small but deeply nested JSON document can exhaust the parser's
        # recursion budget even while remaining under the byte-size limit.
        # Treat that as malformed untrusted input, not an uncaught runtime error.
        raise ReceiptVerificationError("Receipt envelope nesting is too deep.") from error
    except (json.JSONDecodeError, TypeError, ValueError) as error:
        raise ReceiptVerificationError("Receipt envelope JSON is invalid.") from error
    if not isinstance(value, Mapping):
        raise ReceiptVerificationError("Receipt envelope must be a JSON object.")
    return value


async def verify_worker_and_cleanup_receipts(
    assignment: WorkerAssignment,
    worker_envelope: Mapping,
    provider_envelope: Mapping,
    *,
    key_registry: ReceiptKeyRegistry,
    replay_store: ReceiptReplayStore,
    expected_provider_issuer: str,
    now: int | None = None,
) -> VerifiedWorkerReceipt:
    """Verify signatures, assignment fields, and atomic replay for two claims.

    The Worker signs its execution result. The provider separately signs a
    cleanup-status assertion. This function does not authenticate a provider
    API read, bind the provider issuer/resource to a persisted per-attempt
    resource record, or prove authoritative resource absence. Its returned
    ``PASSED`` status is only the Worker claim, never a final broker outcome
    or publication authorization. Both receipt IDs are consumed atomically
    only after structural, assignment-field, time, and signature checks pass.
    """
    if not isinstance(assignment, WorkerAssignment):
        raise ReceiptVerificationError("Worker assignment is invalid.")
    if not isinstance(worker_envelope, Mapping):
        raise ReceiptVerificationError("Worker receipt envelope shape is invalid.")
    if not isinstance(provider_envelope, Mapping):
        raise ReceiptVerificationError("Provider receipt envelope shape is invalid.")
    # Snapshot all caller-controlled mappings before the first await. Otherwise
    # another task could mutate a receipt after its signature is checked but
    # before replay identities or the returned result are constructed.
    try:
        worker_envelope = dict(worker_envelope)
        provider_envelope = dict(provider_envelope)
        if set(worker_envelope) != {"payload", "signature"} or set(provider_envelope) != {"payload", "signature"}:
            raise ReceiptVerificationError("Receipt envelope shape is invalid.")
        if not isinstance(worker_envelope["payload"], Mapping) or not isinstance(provider_envelope["payload"], Mapping):
            raise ReceiptVerificationError("Receipt payload must be an object.")
        worker = dict(worker_envelope["payload"])
        provider = dict(provider_envelope["payload"])
        worker_signature = worker_envelope["signature"]
        provider_signature = provider_envelope["signature"]
    except (KeyError, TypeError, ValueError) as error:
        raise ReceiptVerificationError("Receipt envelope shape is invalid.") from error
    if set(worker) != _WORKER_FIELDS:
        raise ReceiptVerificationError("Worker receipt fields are missing or unsupported.")
    if set(provider) != _PROVIDER_FIELDS:
        raise ReceiptVerificationError("Provider cleanup receipt fields are missing or unsupported.")

    current = int(time.time()) if now is None else now
    if type(current) is not int or current < 1:
        raise ReceiptVerificationError("Receipt verification clock is invalid.")
    for payload in (worker, provider):
        if type(payload["version"]) is not int or payload["version"] != 1:
            raise ReceiptVerificationError("Unsupported receipt version.")
        _check_times(payload, current)
        _check_common_binding(payload, assignment)
        if assignment.assigned_at is not None:
            issued_at = payload["issued_at"]
            earliest = int(assignment.assigned_at.timestamp()) - _MAX_CLOCK_SKEW_SECONDS
            latest = int(assignment.lease_deadline_at.timestamp()) + _MAX_CLOCK_SKEW_SECONDS
            if issued_at < earliest or issued_at > latest:
                raise ReceiptVerificationError(
                    "Receipt issuance is outside the authoritative assignment window."
                )

    if worker["issuer"] != assignment.worker_id or not isinstance(worker["issuer"], str):
        raise ReceiptVerificationError("Worker receipt issuer does not match the assigned worker.")
    if not isinstance(worker["key_id"], str) or not _ID.fullmatch(worker["key_id"]):
        raise ReceiptVerificationError("Worker receipt key identity is invalid.")
    if not isinstance(worker["receipt_id"], str) or not _RECEIPT_ID.fullmatch(worker["receipt_id"]):
        raise ReceiptVerificationError("Worker receipt replay identity is invalid.")
    if not isinstance(worker["status"], str) or worker["status"] not in {
        "PASSED", "FAILED", "TIMED_OUT", "UNSUPPORTED_DEPENDENCY", "INFRA_ERROR"
    }:
        raise ReceiptVerificationError("Worker receipt terminal status is invalid.")
    for field in ("checks_passed", "health_check_passed"):
        if type(worker[field]) is not bool:
            raise ReceiptVerificationError(f"Worker receipt {field} must be boolean.")
    if not isinstance(worker["test_report_sha256"], str) or not _SHA256.fullmatch(worker["test_report_sha256"]):
        raise ReceiptVerificationError("Worker test report digest is invalid.")

    if not isinstance(provider["issuer"], str) or not _ID.fullmatch(provider["issuer"]):
        raise ReceiptVerificationError("Provider receipt issuer is invalid.")
    if (
        not isinstance(expected_provider_issuer, str)
        or not _ID.fullmatch(expected_provider_issuer)
        or provider["issuer"] != expected_provider_issuer
    ):
        raise ReceiptVerificationError("Provider receipt issuer does not match the configured provider.")
    if not isinstance(provider["key_id"], str) or not _ID.fullmatch(provider["key_id"]):
        raise ReceiptVerificationError("Provider receipt key identity is invalid.")
    if not isinstance(provider["receipt_id"], str) or not _RECEIPT_ID.fullmatch(provider["receipt_id"]):
        raise ReceiptVerificationError("Provider receipt replay identity is invalid.")
    if provider["worker_id"] != assignment.worker_id:
        raise ReceiptVerificationError("Provider receipt worker identity does not match the assignment.")
    if not isinstance(provider["resource_id"], str) or not _ID.fullmatch(provider["resource_id"]):
        raise ReceiptVerificationError("Provider resource identity is invalid.")
    if provider["isolation_status"] != "ISOLATED":
        raise ReceiptVerificationError("Provider has not attested an isolated execution boundary.")
    if (
        not isinstance(provider["isolation_attestation_sha256"], str)
        or not _SHA256.fullmatch(provider["isolation_attestation_sha256"])
    ):
        raise ReceiptVerificationError("Provider isolation attestation digest is invalid.")
    if provider["cleanup_status"] != "DELETED":
        raise ReceiptVerificationError("Provider has not attested resource deletion.")
    if provider["issued_at"] < worker["issued_at"] or provider["issued_at"] > worker["expires_at"]:
        raise ReceiptVerificationError("Provider cleanup receipt is outside the Worker execution window.")
    if worker["status"] == "PASSED" and (
        worker["checks_passed"] is not True or worker["health_check_passed"] is not True
    ):
        raise ReceiptVerificationError("PASSED requires successful checks and health verification.")

    await _verify_signature(worker, worker_signature, assignment.worker_id,
                            worker["key_id"], "worker-result", key_registry)
    await _verify_signature(provider, provider_signature, provider["issuer"],
                            provider["key_id"], "provider-cleanup", key_registry)

    entries = (
        ("worker-result", assignment.worker_id, worker["key_id"], worker["receipt_id"]),
        ("provider-cleanup", provider["issuer"], provider["key_id"], provider["receipt_id"]),
    )
    verified_receipt = VerifiedWorkerReceipt(
        assignment=assignment,
        status=worker["status"],
        checks_passed=worker["checks_passed"],
        health_check_passed=worker["health_check_passed"],
        test_report_sha256=worker["test_report_sha256"],
        provider_resource_id=provider["resource_id"],
        provider_receipt_issued_at=provider["issued_at"],
        worker_payload_canonical_json=canonical_receipt_bytes(worker),
        worker_signature_bytes=_signature_bytes(worker_signature),
        provider_payload_canonical_json=canonical_receipt_bytes(provider),
        provider_signature_bytes=_signature_bytes(provider_signature),
    )
    try:
        persist_pair = getattr(replay_store, "persist_verified_pair", None)
        if getattr(replay_store, "requires_atomic_evidence_persistence", False):
            if not callable(persist_pair):
                raise ReceiptTrustUnavailable(
                    "Production receipt adapter does not support atomic evidence persistence."
                )
        if callable(persist_pair):
            accepted = await persist_pair(
                verified_receipt,
                expires_at=max(worker["expires_at"], provider["expires_at"]),
                now=current,
            )
        else:
            # Isolated unit-test fakes may retain the nonce-only protocol.
            # The production PostgreSQL adapter advertises the atomic-only
            # contract and never takes this compatibility path.
            accepted = await replay_store.consume_many(
                entries, expires_at=max(worker["expires_at"], provider["expires_at"]), now=current
            )
    except ReceiptTrustUnavailable:
        raise
    except Exception as error:
        raise ReceiptTrustUnavailable("Durable receipt evidence store is unavailable.") from error
    if accepted is not True:
        raise ReceiptVerificationError(
            "Receipt has already been used or atomic evidence persistence was rejected."
        )

    return verified_receipt


def receipt_payload_sha256(payload: Mapping) -> str:
    """Stable digest useful for audit references; never a signature substitute."""
    return hashlib.sha256(canonical_receipt_bytes(payload)).hexdigest()
