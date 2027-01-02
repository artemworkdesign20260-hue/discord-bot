"""Async PostgreSQL adapters for trusted Worker receipt keys and replay protection.

The pool must connect only to the separately provisioned broker database.
This module never creates connections or provisions keys and never logs key
material. Runtime roles receive EXECUTE on narrowly scoped database functions,
not direct table access.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Protocol

_KEY_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$")
_ISSUER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$")
_WORKER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")
_RECEIPT_ID = re.compile(r"^[A-Za-z0-9_-]{22,128}$")
_PURPOSES = frozenset({"worker-result", "provider-cleanup"})


class ReceiptDatabasePool(Protocol):
    async def fetchval(self, query: str, *args: object) -> object:
        """Execute a parameterized broker SECURITY DEFINER function."""


class PostgresReceiptTrustAdapters:
    """Trusted key lookup and atomic signed-evidence plus replay persistence."""

    requires_atomic_evidence_persistence = True

    def __init__(self, *, pool: ReceiptDatabasePool):
        self._pool = pool

    async def lookup_public_key(self, issuer: str, key_id: str, purpose: str) -> bytes | None:
        issuer_pattern = _WORKER_ID if purpose == "worker-result" else _ISSUER_ID
        if (
            not isinstance(purpose, str)
            or purpose not in _PURPOSES
            or not isinstance(issuer, str)
            or not issuer_pattern.fullmatch(issuer)
            or not isinstance(key_id, str)
            or not _KEY_ID.fullmatch(key_id)
        ):
            return None
        try:
            public_key = await self._pool.fetchval(
                "SELECT public.sandbox_broker_lookup_receipt_key($1, $2, $3)",
                purpose, issuer, key_id,
            )
        except Exception as error:
            raise RuntimeError("Trusted receipt key registry is unavailable.") from error
        if public_key is None:
            return None
        if not isinstance(public_key, bytes) or len(public_key) != 32:
            raise RuntimeError("Trusted receipt key registry returned invalid key material.")
        return public_key

    async def consume_many(
        self,
        entries: tuple[tuple[str, str, str, str], ...],
        *,
        expires_at: int,
        now: int,
    ) -> bool:
        if (
            not isinstance(entries, tuple)
            or len(entries) != 2
            or type(expires_at) is not int
            or type(now) is not int
            or expires_at <= now
        ):
            raise ValueError("Receipt replay arguments are invalid.")
        normalized = []
        for entry in entries:
            if not isinstance(entry, tuple) or len(entry) != 4:
                raise ValueError("Receipt replay identity is invalid.")
            purpose, issuer, key_id, receipt_id = entry
            issuer_pattern = _WORKER_ID if purpose == "worker-result" else _ISSUER_ID
            if (
                not isinstance(purpose, str)
                or purpose not in _PURPOSES
                or not isinstance(issuer, str)
                or not issuer_pattern.fullmatch(issuer)
                or not isinstance(key_id, str)
                or not _KEY_ID.fullmatch(key_id)
                or not isinstance(receipt_id, str)
                or not _RECEIPT_ID.fullmatch(receipt_id)
            ):
                raise ValueError("Receipt replay identity is invalid.")
            normalized.append({
                "purpose": purpose,
                "issuer": issuer,
                "key_id": key_id,
                "receipt_id": receipt_id,
            })
        if len({(x["purpose"], x["issuer"], x["key_id"], x["receipt_id"]) for x in normalized}) != 2:
            raise ValueError("Receipt replay identities must be distinct.")
        purposes = [entry["purpose"] for entry in normalized]
        if purposes.count("worker-result") != 1 or purposes.count("provider-cleanup") != 1:
            raise ValueError("Receipt replay requires one Worker and one provider receipt.")
        try:
            expiry = datetime.fromtimestamp(expires_at, tz=timezone.utc)
            payload = json.dumps(normalized, sort_keys=True, separators=(",", ":"), allow_nan=False)
            accepted = await self._pool.fetchval(
                "SELECT public.sandbox_broker_consume_receipt_nonces($1::jsonb, $2::timestamptz)",
                payload, expiry,
            )
        except Exception as error:
            raise RuntimeError("Durable receipt replay store is unavailable.") from error
        if type(accepted) is not bool:
            raise RuntimeError("Receipt replay store returned an invalid result.")
        return accepted

    async def persist_verified_pair(
        self,
        verified_receipt: object,
        *,
        expires_at: int,
        now: int,
    ) -> bool:
        """Atomically store exact signed bytes and both replay IDs in PostgreSQL.

        This production path deliberately has no nonce-only fallback. The
        caller must have verified both signatures before constructing the
        VerifiedWorkerReceipt object supplied here.
        """
        assignment = getattr(verified_receipt, "assignment", None)
        if (
            assignment is None
            or type(expires_at) is not int
            or type(now) is not int
            or expires_at <= now
        ):
            raise ValueError("Verified receipt persistence arguments are invalid.")
        assigned_at = getattr(assignment, "assigned_at", None)
        lease_deadline_at = getattr(assignment, "lease_deadline_at", None)
        if (
            getattr(assignment, "platform", None) != "Discord"
            or not isinstance(assigned_at, datetime)
            or not isinstance(lease_deadline_at, datetime)
            or assigned_at.tzinfo is None
            or lease_deadline_at.tzinfo is None
            or assigned_at.utcoffset() is None
            or lease_deadline_at.utcoffset() is None
            or assigned_at > lease_deadline_at
        ):
            raise ValueError("Authoritative assignment snapshot is incomplete.")
        worker_payload = getattr(verified_receipt, "worker_payload_canonical_json", None)
        worker_signature = getattr(verified_receipt, "worker_signature_bytes", None)
        provider_payload = getattr(verified_receipt, "provider_payload_canonical_json", None)
        provider_signature = getattr(verified_receipt, "provider_signature_bytes", None)
        if (
            not isinstance(worker_payload, bytes) or not 1 <= len(worker_payload) <= 16 * 1024
            or not isinstance(provider_payload, bytes) or not 1 <= len(provider_payload) <= 16 * 1024
            or not isinstance(worker_signature, bytes) or len(worker_signature) != 64
            or not isinstance(provider_signature, bytes) or len(provider_signature) != 64
        ):
            raise ValueError("Verified receipt signed bytes are invalid.")
        assignment_snapshot = {
            "job_id": assignment.job_id,
            "tenant_id": assignment.tenant_id,
            "attempt_count": assignment.attempt_count,
            "worker_id": assignment.worker_id,
            "lease_revision": assignment.lease_revision,
            "artifact_sha256": assignment.artifact_sha256,
            "platform": assignment.platform,
            "qa_profile": assignment.qa_profile,
            "runner_image_digest": assignment.runner_image_digest,
            "assigned_at": assigned_at.isoformat(),
            "lease_deadline_at": lease_deadline_at.isoformat(),
        }
        try:
            assignment_json = json.dumps(
                assignment_snapshot, sort_keys=True, separators=(",", ":"), allow_nan=False
            )
            expiry = datetime.fromtimestamp(expires_at, tz=timezone.utc)
            accepted = await self._pool.fetchval(
                """
                SELECT public.sandbox_broker_persist_verified_receipt_pair(
                    $1::jsonb, $2::bytea, $3::bytea, $4::bytea, $5::bytea, $6::timestamptz
                )
                """,
                assignment_json,
                worker_payload,
                worker_signature,
                provider_payload,
                provider_signature,
                expiry,
            )
        except Exception as error:
            raise RuntimeError("Atomic receipt evidence persistence is unavailable.") from error
        if type(accepted) is not bool:
            raise RuntimeError("Atomic receipt evidence persistence returned an invalid result.")
        return accepted

