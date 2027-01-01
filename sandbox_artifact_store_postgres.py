"""Asyncpg adapter for immutable manifests in the dedicated broker database.

The adapter calls only SECURITY DEFINER functions. It does not accept a DSN,
open connections, or grant direct table access. Supply a separately provisioned
asyncpg pool connected to the dedicated broker database, never Grox production.
"""
from __future__ import annotations

import re
from typing import Protocol

_OBJECT_KEY = re.compile(r"^v1/[0-9a-f]{64}$")
_MIN_MANIFEST_BYTES = 12
_MAX_MANIFEST_BYTES = 9 * 1024 * 1024


class ArtifactDatabasePool(Protocol):
    async def fetchval(self, query: str, *args: object) -> object:
        """Execute a parameterized scalar query using the injected asyncpg pool."""


class PostgresArtifactObjectBackend:
    """Atomic immutable storage through narrowly granted broker SQL functions."""

    def __init__(self, *, pool: ArtifactDatabasePool):
        self._pool = pool

    @staticmethod
    def _validate_key(object_key: str) -> None:
        if not isinstance(object_key, str) or not _OBJECT_KEY.fullmatch(object_key):
            raise ValueError("Artifact object key is invalid.")

    @staticmethod
    def _validate_payload(payload: bytes) -> None:
        if (
            not isinstance(payload, bytes)
            or not _MIN_MANIFEST_BYTES <= len(payload) <= _MAX_MANIFEST_BYTES
        ):
            raise ValueError("Artifact manifest payload size is invalid.")

    async def put_if_absent(self, object_key: str, payload: bytes) -> bool:
        self._validate_key(object_key)
        self._validate_payload(payload)
        inserted = await self._pool.fetchval(
            "SELECT public.sandbox_broker_put_artifact($1, $2)",
            object_key,
            payload,
        )
        if type(inserted) is not bool:
            raise RuntimeError("Artifact database returned an invalid write result.")
        return inserted

    async def get(self, object_key: str) -> bytes | None:
        self._validate_key(object_key)
        payload = await self._pool.fetchval(
            "SELECT public.sandbox_broker_get_artifact($1)",
            object_key,
        )
        if payload is None:
            return None
        if not isinstance(payload, bytes):
            raise RuntimeError("Artifact database returned an invalid payload.")
        if not _MIN_MANIFEST_BYTES <= len(payload) <= _MAX_MANIFEST_BYTES:
            raise RuntimeError("Artifact database returned an invalid payload size.")
        return payload
