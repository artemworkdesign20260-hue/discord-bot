"""Tenant-scoped immutable artifact storage adapter contract.

The backend must provide atomic put-if-absent semantics and exact-key reads.
This module owns key derivation and digest verification; it never accepts URLs
or caller-selected object keys. A durable cloud backend and database binding
must be supplied by the private broker deployment.
"""
from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from isolated_generated_project_qa import artifact_sha256
from sandbox_artifact_manifest import (
    decode_artifact_manifest,
    encode_artifact_manifest,
)

_TENANT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_OBJECT_KEY = re.compile(r"^v1/[0-9a-f]{64}$")


class ArtifactStoreError(RuntimeError):
    """Base class for safe, non-secret artifact storage failures."""


class ArtifactNotFound(ArtifactStoreError):
    """The tenant-scoped immutable artifact does not exist."""


class ArtifactIntegrityError(ArtifactStoreError):
    """Stored bytes do not match the requested tenant and artifact digest."""


class ArtifactObjectBackend(Protocol):
    """Private object backend; put_if_absent must be atomic across workers."""

    async def put_if_absent(self, object_key: str, payload: bytes) -> bool:
        """Store exact bytes iff key is absent; return False if it already exists."""

    async def get(self, object_key: str) -> bytes | None:
        """Return exact bytes for the key, or None when absent."""


@dataclass(frozen=True, slots=True)
class ArtifactReceipt:
    object_key: str
    artifact_sha256: str


class TenantArtifactStore:
    """Derive opaque tenant-scoped keys and verify immutable manifest bytes."""

    def __init__(self, *, backend: ArtifactObjectBackend, key_secret: bytes):
        if not isinstance(key_secret, bytes) or len(key_secret) < 32:
            raise ValueError("Artifact key secret must contain at least 32 bytes.")
        self._backend = backend
        self._key_secret = bytes(key_secret)

    @staticmethod
    def _validate_tenant(tenant_id: str) -> None:
        if not isinstance(tenant_id, str) or not _TENANT_ID.fullmatch(tenant_id):
            raise ValueError("Artifact tenant identity is invalid.")

    @staticmethod
    def _validate_digest(digest: str) -> None:
        if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
            raise ValueError("Artifact digest is invalid.")

    def _object_key(self, tenant_id: str, digest: str) -> str:
        self._validate_tenant(tenant_id)
        self._validate_digest(digest)
        message = b"grox-artifact-v1\x00" + tenant_id.encode("ascii") + b"\x00" + digest.encode("ascii")
        opaque = hmac.new(self._key_secret, message, hashlib.sha256).hexdigest()
        return "v1/" + opaque

    async def put(self, tenant_id: str, files: Mapping[str, str]) -> ArtifactReceipt:
        """Persist an immutable manifest under a server-derived tenant key."""
        self._validate_tenant(tenant_id)
        normalized = dict(files) if isinstance(files, Mapping) else files
        digest = artifact_sha256(normalized)
        payload = encode_artifact_manifest(normalized)
        object_key = self._object_key(tenant_id, digest)
        inserted = await self._backend.put_if_absent(object_key, payload)
        if type(inserted) is not bool:
            raise ArtifactStoreError("Artifact backend returned an invalid write result.")
        if not inserted:
            existing = await self._backend.get(object_key)
            if existing is None or existing != payload:
                raise ArtifactIntegrityError("Existing immutable artifact conflicts with its digest.")
        return ArtifactReceipt(object_key=object_key, artifact_sha256=digest)

    async def get(
        self, tenant_id: str, object_key: str, expected_sha256: str
    ) -> dict[str, str]:
        """Fetch only the key derived for this tenant and verify bytes and digest."""
        expected_key = self._object_key(tenant_id, expected_sha256)
        if not isinstance(object_key, str) or not _OBJECT_KEY.fullmatch(object_key):
            raise ValueError("Artifact object key is invalid.")
        if not hmac.compare_digest(object_key, expected_key):
            raise ArtifactNotFound("Artifact is unavailable for this tenant.")
        payload = await self._backend.get(expected_key)
        if payload is None:
            raise ArtifactNotFound("Artifact was not found.")
        try:
            return decode_artifact_manifest(payload, expected_sha256)
        except ValueError as error:
            raise ArtifactIntegrityError("Stored artifact failed integrity verification.") from error
