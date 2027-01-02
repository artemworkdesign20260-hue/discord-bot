"""Fenced PostgreSQL supervisor primitives for the dedicated QA broker.

This module claims jobs, binds a worker/image assignment to the current lease,
and heartbeats. It does not launch containers, execute generated code, attest
isolation, or finalize results.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol

from sandbox_worker_receipts import (
    ReceiptTrustUnavailable,
    ReceiptVerificationError,
    VerifiedWorkerReceipt,
    WorkerAssignment,
    parse_receipt_envelope,
    verify_worker_and_cleanup_receipts,
)

_JOB_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$")
_TENANT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
def _valid_lease_times(deadline_at: object, lease_expires_at: object) -> bool:
    """Require timezone-aware DB timestamps with expiry no later than deadline."""
    if not isinstance(deadline_at, datetime) or not isinstance(lease_expires_at, datetime):
        return False
    if deadline_at.tzinfo is None or lease_expires_at.tzinfo is None:
        return False
    try:
        if deadline_at.utcoffset() is None or lease_expires_at.utcoffset() is None:
            return False
        return lease_expires_at <= deadline_at
    except (TypeError, ValueError, OverflowError):
        return False


_SAFE_SUPERVISOR = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SAFE_WORKER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")
_RUNNER_IMAGE_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_SAFE_PROVIDER_ISSUER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$")


class SupervisorDatabasePool(Protocol):
    async def fetchval(self, query: str, *args: object) -> object:
        """Execute a parameterized broker SECURITY DEFINER function."""


@dataclass(frozen=True, slots=True)
class BrokerLease:
    supervisor_id: str
    job_id: str
    tenant_id: str
    artifact_ref: str
    artifact_sha256: str
    platform: str
    qa_profile: str
    attempt_count: int
    revision: int
    deadline_at: object
    lease_expires_at: object
    _lease_token: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class AuthoritativeWorkerAssignment:
    """Complete current assignment snapshot returned by the broker database.

    This is a read snapshot only. Receipt persistence must re-check the full
    tuple under the same database transaction that stores evidence/nonces.
    """
    job_id: str
    tenant_id: str
    attempt_count: int
    worker_id: str
    lease_revision: int
    artifact_sha256: str
    platform: str
    qa_profile: str
    runner_image_digest: str
    assigned_at: datetime
    lease_deadline_at: datetime


class PostgresBrokerSupervisor:
    """Narrow claim/heartbeat adapter; keep raw lease tokens process-local."""

    def __init__(
        self,
        *,
        pool: SupervisorDatabasePool,
        supervisor_id: str,
        lease_seconds: int = 60,
        token_factory=secrets.token_urlsafe,
        receipt_trust_adapter: object | None = None,
        expected_provider_issuer: str | None = None,
    ):
        if not isinstance(supervisor_id, str) or not _SAFE_SUPERVISOR.fullmatch(supervisor_id):
            raise ValueError("Broker supervisor identity is invalid.")
        if type(lease_seconds) is not int or not 10 <= lease_seconds <= 300:
            raise ValueError("Broker lease duration must be between 10 and 300 seconds.")
        self._pool = pool
        self._supervisor_id = supervisor_id
        self._lease_seconds = lease_seconds
        if expected_provider_issuer is not None and (
            not isinstance(expected_provider_issuer, str)
            or not _SAFE_PROVIDER_ISSUER.fullmatch(expected_provider_issuer)
        ):
            raise ValueError("Configured Provider receipt issuer is invalid.")
        self._token_factory = token_factory
        self._receipt_trust_adapter = receipt_trust_adapter
        self._expected_provider_issuer = expected_provider_issuer

    async def claim_one(self) -> BrokerLease | None:
        token = self._token_factory(32)
        if not isinstance(token, str) or len(token) < 32:
            raise RuntimeError("Broker lease token generator returned invalid material.")
        try:
            token_bytes = token.encode("ascii")
        except UnicodeEncodeError as exc:
            raise RuntimeError("Broker lease token generator returned invalid material.") from exc
        token_hash = hashlib.sha256(token_bytes).hexdigest()
        row = await self._pool.fetchval(
            "SELECT public.sandbox_broker_claim_job($1, $2, $3)",
            self._supervisor_id,
            token_hash,
            self._lease_seconds,
        )
        if row is None:
            return None
        if not isinstance(row, Mapping):
            raise RuntimeError("Broker claim function returned an invalid record.")
        expected = {
            "job_id", "tenant_id", "artifact_ref", "artifact_sha256",
            "platform", "qa_profile", "attempt_count", "revision",
            "deadline_at", "lease_expires_at",
        }
        if set(row) != expected:
            raise RuntimeError("Broker claim function returned an invalid record.")
        digest = row["artifact_sha256"]
        if (
            not isinstance(row["job_id"], str) or not _JOB_ID.fullmatch(row["job_id"])
            or not isinstance(row["tenant_id"], str) or not _TENANT_ID.fullmatch(row["tenant_id"])
            or not isinstance(digest, str) or not _SHA256.fullmatch(digest)
            or row["artifact_ref"] != "sha256:" + digest
            or row["platform"] != "Discord"
            or row["qa_profile"] != "discord-offline-v1"
            or type(row["attempt_count"]) is not int or row["attempt_count"] < 1
            or type(row["revision"]) is not int or row["revision"] < 1
            or not _valid_lease_times(row["deadline_at"], row["lease_expires_at"])
        ):
            raise RuntimeError("Broker claim function returned an invalid record.")
        return BrokerLease(
            supervisor_id=self._supervisor_id,
            job_id=row["job_id"],
            tenant_id=row["tenant_id"],
            artifact_ref=row["artifact_ref"],
            artifact_sha256=digest,
            platform=row["platform"],
            qa_profile=row["qa_profile"],
            attempt_count=row["attempt_count"],
            revision=row["revision"],
            deadline_at=row["deadline_at"],
            lease_expires_at=row["lease_expires_at"],
            _lease_token=token,
        )

    async def assign_worker(
        self,
        lease: BrokerLease,
        *,
        worker_id: str,
        runner_image_digest: str,
    ) -> bool:
        """Bind one immutable worker/image identity to the current live lease.

        A True result means the assignment was persisted. It does not launch a
        worker or prove that the selected image is available or isolated.
        """
        if not isinstance(lease, BrokerLease):
            raise ValueError("Broker lease is invalid.")
        digest = lease.artifact_sha256
        if (
            lease.supervisor_id != self._supervisor_id
            or not isinstance(lease.job_id, str)
            or not _JOB_ID.fullmatch(lease.job_id)
            or not isinstance(lease.tenant_id, str)
            or not _TENANT_ID.fullmatch(lease.tenant_id)
            or not isinstance(digest, str)
            or not _SHA256.fullmatch(digest)
            or lease.artifact_ref != "sha256:" + digest
            or lease.platform != "Discord"
            or lease.qa_profile != "discord-offline-v1"
            or type(lease.attempt_count) is not int
            or lease.attempt_count < 1
            or type(lease.revision) is not int
            or lease.revision < 1
            or not _valid_lease_times(lease.deadline_at, lease.lease_expires_at)
            or not isinstance(lease._lease_token, str)
            or len(lease._lease_token) < 32
            or not isinstance(worker_id, str)
            or not _SAFE_WORKER.fullmatch(worker_id)
            or not isinstance(runner_image_digest, str)
            or not _RUNNER_IMAGE_DIGEST.fullmatch(runner_image_digest)
        ):
            raise ValueError("Broker worker assignment identity is invalid.")
        try:
            token_bytes = lease._lease_token.encode("ascii")
        except UnicodeEncodeError as exc:
            raise ValueError("Broker worker assignment identity is invalid.") from exc
        token_hash = hashlib.sha256(token_bytes).hexdigest()
        result = await self._pool.fetchval(
            "SELECT public.sandbox_broker_assign_worker($1, $2, $3, $4, $5, $6, $7, $8, $9)",
            lease.job_id,
            self._supervisor_id,
            token_hash,
            lease.revision,
            lease.attempt_count,
            lease.tenant_id,
            digest,
            worker_id,
            runner_image_digest,
        )
        if type(result) is not bool:
            raise RuntimeError("Broker worker assignment function returned an invalid result.")
        return result

    async def authorize_worker_launch(
        self,
        lease: BrokerLease,
        *,
        worker_id: str,
        runner_image_digest: str,
    ) -> bool:
        """Re-check the live lease, exact assignment, and current image approval.

        Call immediately before handing execution to a runtime provider. A
        True result authorizes only this launch attempt at check time; it does
        not itself start a process or prove runtime isolation.
        """
        if not isinstance(lease, BrokerLease):
            raise ValueError("Broker lease is invalid.")
        digest = lease.artifact_sha256
        if (
            lease.supervisor_id != self._supervisor_id
            or not isinstance(lease.job_id, str)
            or not _JOB_ID.fullmatch(lease.job_id)
            or not isinstance(lease.tenant_id, str)
            or not _TENANT_ID.fullmatch(lease.tenant_id)
            or not isinstance(digest, str)
            or not _SHA256.fullmatch(digest)
            or lease.artifact_ref != "sha256:" + digest
            or lease.platform != "Discord"
            or lease.qa_profile != "discord-offline-v1"
            or type(lease.attempt_count) is not int
            or lease.attempt_count < 1
            or type(lease.revision) is not int
            or lease.revision < 1
            or not _valid_lease_times(lease.deadline_at, lease.lease_expires_at)
            or not isinstance(lease._lease_token, str)
            or len(lease._lease_token) < 32
            or not isinstance(worker_id, str)
            or not _SAFE_WORKER.fullmatch(worker_id)
            or not isinstance(runner_image_digest, str)
            or not _RUNNER_IMAGE_DIGEST.fullmatch(runner_image_digest)
        ):
            raise ValueError("Broker worker launch identity is invalid.")
        try:
            token_bytes = lease._lease_token.encode("ascii")
        except UnicodeEncodeError as exc:
            raise ValueError("Broker worker launch identity is invalid.") from exc
        token_hash = hashlib.sha256(token_bytes).hexdigest()
        result = await self._pool.fetchval(
            "SELECT public.sandbox_broker_worker_launch_is_authorized($1, $2, $3, $4, $5, $6, $7, $8, $9)",
            lease.job_id,
            self._supervisor_id,
            token_hash,
            lease.revision,
            lease.attempt_count,
            lease.tenant_id,
            digest,
            worker_id,
            runner_image_digest,
        )
        if type(result) is not bool:
            raise RuntimeError("Broker worker launch authorization returned an invalid result.")
        return result

    async def lookup_current_worker_assignment(
        self,
        *,
        job_id: str,
        attempt_count: int,
        worker_id: str,
        lease_revision: int,
    ) -> AuthoritativeWorkerAssignment | None:
        """Fetch the complete current assignment snapshot from the broker DB.

        The result is not an authorization token: the evidence-persistence
        transaction must independently re-check this tuple against the job
        and immutable assignment ledger before accepting either receipt.
        """
        if (
            not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id)
            or type(attempt_count) is not int or attempt_count < 1
            or not isinstance(worker_id, str) or not _SAFE_WORKER.fullmatch(worker_id)
            or type(lease_revision) is not int or lease_revision < 1
        ):
            raise ValueError("Current Worker assignment lookup identity is invalid.")
        try:
            row = await self._pool.fetchval(
                "SELECT public.sandbox_broker_lookup_current_worker_assignment($1, $2, $3, $4)",
                job_id, attempt_count, worker_id, lease_revision,
            )
        except Exception as error:
            raise RuntimeError("Current Worker assignment lookup is unavailable.") from error
        if row is None:
            return None
        if isinstance(row, str):
            try:
                row = json.loads(row)
            except (TypeError, ValueError, RecursionError) as error:
                raise RuntimeError(
                    "Current Worker assignment lookup returned an invalid record."
                ) from error
        if not isinstance(row, Mapping):
            raise RuntimeError("Current Worker assignment lookup returned an invalid record.")
        expected = {
            "job_id", "tenant_id", "attempt_count", "worker_id", "lease_revision",
            "artifact_sha256", "platform", "qa_profile", "runner_image_digest",
            "assigned_at", "lease_deadline_at",
        }
        if set(row) != expected:
            raise RuntimeError("Current Worker assignment lookup returned an invalid record.")
        assigned_at = row["assigned_at"]
        deadline_at = row["lease_deadline_at"]
        if isinstance(assigned_at, str):
            try:
                assigned_at = datetime.fromisoformat(assigned_at)
            except (TypeError, ValueError, OverflowError) as error:
                raise RuntimeError(
                    "Current Worker assignment lookup returned an invalid record."
                ) from error
        if isinstance(deadline_at, str):
            try:
                deadline_at = datetime.fromisoformat(deadline_at)
            except (TypeError, ValueError, OverflowError) as error:
                raise RuntimeError(
                    "Current Worker assignment lookup returned an invalid record."
                ) from error
        if (
            row["job_id"] != job_id
            or not isinstance(row["tenant_id"], str)
            or not _TENANT_ID.fullmatch(row["tenant_id"])
            or row["attempt_count"] != attempt_count
            or type(row["attempt_count"]) is not int
            or row["worker_id"] != worker_id
            or type(row["lease_revision"]) is not int
            or row["lease_revision"] != lease_revision
            or not isinstance(row["artifact_sha256"], str)
            or not _SHA256.fullmatch(row["artifact_sha256"])
            or row["platform"] != "Discord"
            or row["qa_profile"] != "discord-offline-v1"
            or not isinstance(row["runner_image_digest"], str)
            or not _RUNNER_IMAGE_DIGEST.fullmatch(row["runner_image_digest"])
            or not isinstance(assigned_at, datetime)
            or not isinstance(deadline_at, datetime)
            or assigned_at.tzinfo is None or deadline_at.tzinfo is None
            or assigned_at.utcoffset() is None or deadline_at.utcoffset() is None
        ):
            raise RuntimeError("Current Worker assignment lookup returned an invalid record.")
        try:
            if assigned_at >= deadline_at:
                raise RuntimeError("Current Worker assignment lookup returned an invalid record.")
        except (TypeError, ValueError, OverflowError) as error:
            raise RuntimeError("Current Worker assignment lookup returned an invalid record.") from error
        return AuthoritativeWorkerAssignment(
            job_id=job_id,
            tenant_id=row["tenant_id"],
            attempt_count=attempt_count,
            worker_id=worker_id,
            lease_revision=lease_revision,
            artifact_sha256=row["artifact_sha256"],
            platform=row["platform"],
            qa_profile=row["qa_profile"],
            runner_image_digest=row["runner_image_digest"],
            assigned_at=assigned_at,
            lease_deadline_at=deadline_at,
        )


    async def ingest_worker_receipts(
        self,
        *,
        job_id: str,
        attempt_count: int,
        worker_id: str,
        lease_revision: int,
        worker_envelope: bytes | str,
        provider_envelope: bytes | str,
        now: int | None = None,
    ) -> VerifiedWorkerReceipt:
        """Verify and atomically persist one dual-signed receipt pair.

        The assignment is fetched from the broker database immediately before
        verification. The evidence persistence SQL function re-checks the
        complete tuple while holding the current job row lock, closing the
        lookup-to-insert race. This method never records an outcome, finalizes
        cleanup, or publishes an artifact.
        """
        adapter = self._receipt_trust_adapter
        if (
            adapter is None
            or getattr(adapter, "requires_atomic_evidence_persistence", False) is not True
            or not callable(getattr(adapter, "lookup_public_key", None))
            or not callable(getattr(adapter, "persist_verified_pair", None))
        ):
            raise ReceiptTrustUnavailable(
                "Supervisor requires the production atomic receipt evidence adapter."
            )
        if self._expected_provider_issuer is None:
            raise ReceiptTrustUnavailable(
                "Supervisor Provider receipt issuer is not configured."
            )

        worker_document = parse_receipt_envelope(worker_envelope)
        provider_document = parse_receipt_envelope(provider_envelope)
        snapshot = await self.lookup_current_worker_assignment(
            job_id=job_id,
            attempt_count=attempt_count,
            worker_id=worker_id,
            lease_revision=lease_revision,
        )
        if snapshot is None:
            raise ReceiptVerificationError(
                "Worker receipt assignment is no longer the current live assignment."
            )

        assignment = WorkerAssignment(
            job_id=snapshot.job_id,
            tenant_id=snapshot.tenant_id,
            attempt_count=snapshot.attempt_count,
            worker_id=snapshot.worker_id,
            lease_revision=snapshot.lease_revision,
            artifact_sha256=snapshot.artifact_sha256,
            qa_profile=snapshot.qa_profile,
            runner_image_digest=snapshot.runner_image_digest,
            platform=snapshot.platform,
            assigned_at=snapshot.assigned_at,
            lease_deadline_at=snapshot.lease_deadline_at,
        )
        return await verify_worker_and_cleanup_receipts(
            assignment,
            worker_document,
            provider_document,
            key_registry=adapter,
            replay_store=adapter,
            expected_provider_issuer=self._expected_provider_issuer,
            now=now,
        )

    async def heartbeat(self, lease: BrokerLease) -> bool:
        if not isinstance(lease, BrokerLease):
            raise ValueError("Broker lease is invalid.")
        digest = lease.artifact_sha256
        if (
            lease.supervisor_id != self._supervisor_id
            or not isinstance(lease.job_id, str)
            or not _JOB_ID.fullmatch(lease.job_id)
            or not isinstance(lease.tenant_id, str)
            or not _TENANT_ID.fullmatch(lease.tenant_id)
            or not isinstance(digest, str)
            or not _SHA256.fullmatch(digest)
            or lease.artifact_ref != "sha256:" + digest
            or lease.platform != "Discord"
            or lease.qa_profile != "discord-offline-v1"
            or type(lease.attempt_count) is not int
            or lease.attempt_count < 1
            or type(lease.revision) is not int
            or lease.revision < 1
            or not _valid_lease_times(lease.deadline_at, lease.lease_expires_at)
            or not isinstance(lease._lease_token, str)
            or len(lease._lease_token) < 32
        ):
            raise ValueError("Broker lease identity or shape is invalid.")
        try:
            token_bytes = lease._lease_token.encode("ascii")
        except UnicodeEncodeError as exc:
            raise ValueError("Broker lease identity is invalid.") from exc
        token_hash = hashlib.sha256(token_bytes).hexdigest()
        result = await self._pool.fetchval(
            "SELECT public.sandbox_broker_heartbeat_job($1, $2, $3, $4, $5)",
            lease.job_id,
            self._supervisor_id,
            token_hash,
            lease.revision,
            self._lease_seconds,
        )
        if type(result) is not bool:
            raise RuntimeError("Broker heartbeat function returned an invalid result.")
        return result
