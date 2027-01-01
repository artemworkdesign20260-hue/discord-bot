"""Trusted PostgreSQL/KMS adapters for the private broker HTTP API.

This module is dependency-injected. The API process supplies an asyncpg pool
connected only to the dedicated broker database and a KMS decryptor that
authenticates the supplied encryption context. No credentials or DSNs are read
from environment variables here, and no secret material is logged.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Protocol

from sandbox_broker_protocol import QAJobSubmission

_KEY_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$")
_TENANT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$")
_NONCE = re.compile(r"^[A-Za-z0-9_-]{22,128}$")


class BrokerAuthDatabasePool(Protocol):
    async def fetchrow(self, query: str, *args: object) -> Mapping | None:
        """Fetch one row using a parameterized query."""

    async def fetchval(self, query: str, *args: object) -> object:
        """Fetch one scalar using a parameterized query."""


class BrokerKMSDecryptor(Protocol):
    async def decrypt(
        self,
        *,
        ciphertext: bytes,
        key_ref: str,
        encryption_context: Mapping[str, str],
    ) -> bytes:
        """Decrypt authenticated ciphertext; context must be cryptographically bound."""


class PostgresBrokerAuthAdapters:
    """Build credential lookup and atomic nonce callbacks for create_broker_app."""

    def __init__(self, *, pool: BrokerAuthDatabasePool, kms: BrokerKMSDecryptor):
        self._pool = pool
        self._kms = kms

    async def credential_lookup(self, key_id: str) -> tuple[bytes, str, int] | None:
        if not isinstance(key_id, str) or not _KEY_ID.fullmatch(key_id):
            return None
        row = await self._pool.fetchrow(
            "SELECT tenant_id, encrypted_secret, encryption_key_ref, credential_version "
            "FROM public.sandbox_broker_get_credential($1)",
            key_id,
        )
        if row is None:
            return None
        tenant_id = row["tenant_id"]
        ciphertext = row["encrypted_secret"]
        key_ref = row["encryption_key_ref"]
        version = row["credential_version"]
        if (
            not isinstance(tenant_id, str)
            or not _TENANT_ID.fullmatch(tenant_id)
            or not isinstance(ciphertext, bytes)
            or not 32 <= len(ciphertext) <= 4096
            or not isinstance(key_ref, str)
            or not key_ref
            or type(version) is not int
            or version < 1
        ):
            raise RuntimeError("Broker credential registry returned an invalid record.")
        secret = await self._kms.decrypt(
            ciphertext=ciphertext,
            key_ref=key_ref,
            encryption_context={
                "purpose": "grox-sandbox-broker-hmac-v1",
                "key_id": key_id,
                "tenant_id": tenant_id,
                "credential_version": str(version),
            },
        )
        if not isinstance(secret, bytes) or len(secret) < 32:
            raise RuntimeError("Broker KMS returned an invalid signing key.")
        return secret, tenant_id, version

    async def enqueue_job(
        self, tenant_id: str, submission: QAJobSubmission
    ) -> Mapping[str, object]:
        """Enqueue for the authenticated tenant; never accept tenant from payload."""
        if not isinstance(tenant_id, str) or not _TENANT_ID.fullmatch(tenant_id):
            raise ValueError("Broker tenant identity is invalid.")
        if not isinstance(submission, QAJobSubmission):
            raise ValueError("Broker job submission is invalid.")
        result = await self._pool.fetchval(
            "SELECT public.sandbox_broker_enqueue_job($1, $2, $3, $4, $5)",
            submission.idempotency_key,
            tenant_id,
            submission.artifact_sha256,
            submission.deadline_seconds,
            submission.max_attempts,
        )
        if (
            not isinstance(result, Mapping)
            or set(result) != {"job_id", "state", "artifact_sha256"}
            or not isinstance(result["job_id"], str)
            or not isinstance(result["state"], str)
            or not isinstance(result["artifact_sha256"], str)
        ):
            raise RuntimeError("Broker enqueue function returned an invalid result.")
        if result["state"] not in {"QUEUED", "EXISTING"}:
            raise RuntimeError("Broker enqueue function returned an invalid state.")
        if result["artifact_sha256"] != submission.artifact_sha256:
            raise RuntimeError("Broker enqueue function returned a mismatched artifact.")
        return dict(result)

    async def consume_nonce(
        self, key_id: str, nonce: str, credential_version: int, expires_at: int
    ) -> bool:
        if (
            not isinstance(key_id, str)
            or not _KEY_ID.fullmatch(key_id)
            or not isinstance(nonce, str)
            or not _NONCE.fullmatch(nonce)
            or type(credential_version) is not int
            or credential_version < 1
            or type(expires_at) is not int
        ):
            raise ValueError("Broker nonce arguments are invalid.")
        expiry = datetime.fromtimestamp(expires_at, tz=timezone.utc)
        accepted = await self._pool.fetchval(
            "SELECT public.sandbox_broker_consume_nonce($1, $2, $3, $4)",
            key_id,
            nonce,
            credential_version,
            expiry,
        )
        if type(accepted) is not bool:
            raise RuntimeError("Broker nonce registry returned an invalid result.")
        return accepted
