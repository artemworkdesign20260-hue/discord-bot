"""Deterministic, bounded byte representation for immutable QA artifacts.

This is a serialization contract, not an object-storage implementation. A future
private store must persist these exact bytes under a tenant-scoped opaque key and
verify the decoded manifest digest before returning files to a supervisor.
"""
from __future__ import annotations

import struct
from collections.abc import Mapping

from isolated_generated_project_qa import (
    MAX_ARTIFACT_FILES,
    MAX_ARTIFACT_FILE_BYTES,
    MAX_ARTIFACT_PATH_BYTES,
    MAX_ARTIFACT_TOTAL_BYTES,
    artifact_sha256,
)

_MAGIC = b"GROXQA1\x00"
_COUNT = struct.Struct(">I")
_LENGTHS = struct.Struct(">II")
# The canonical content+path budget is 8 MiB; framing adds 8 bytes per file.
MAX_MANIFEST_BYTES = (
    len(_MAGIC) + _COUNT.size
    + MAX_ARTIFACT_TOTAL_BYTES
    + MAX_ARTIFACT_FILES * _LENGTHS.size
)


def encode_artifact_manifest(files: Mapping[str, str]) -> bytes:
    """Encode project files deterministically using bounded length-prefixed fields."""
    if not isinstance(files, Mapping) or not files:
        raise ValueError("Artifact manifest must contain at least one file.")
    # Reuse the canonical path/content validation and size accounting.
    artifact_sha256(dict(files))
    entries = sorted(files.items(), key=lambda item: item[0])
    output = bytearray(_MAGIC)
    output.extend(_COUNT.pack(len(entries)))
    for path, content in entries:
        path_bytes = path.encode("utf-8")
        content_bytes = content.encode("utf-8")
        if len(path_bytes) > MAX_ARTIFACT_PATH_BYTES:
            raise ValueError("Artifact path exceeds the manifest limit.")
        if len(content_bytes) > MAX_ARTIFACT_FILE_BYTES:
            raise ValueError("Artifact file exceeds the manifest limit.")
        output.extend(_LENGTHS.pack(len(path_bytes), len(content_bytes)))
        output.extend(path_bytes)
        output.extend(content_bytes)
        if len(output) > MAX_MANIFEST_BYTES:
            raise ValueError("Artifact manifest exceeds its encoded size limit.")
    return bytes(output)


def decode_artifact_manifest(payload: bytes, expected_sha256: str) -> dict[str, str]:
    """Decode a manifest only when its structure and canonical content digest match."""
    if not isinstance(payload, bytes):
        raise ValueError("Artifact manifest payload must be bytes.")
    if len(payload) > MAX_MANIFEST_BYTES or len(payload) < len(_MAGIC) + _COUNT.size:
        raise ValueError("Artifact manifest size is invalid.")
    if (
        not isinstance(expected_sha256, str)
        or len(expected_sha256) != 64
        or any(character not in "0123456789abcdef" for character in expected_sha256)
    ):
        raise ValueError("Expected artifact digest is invalid.")
    offset = 0
    if payload[:len(_MAGIC)] != _MAGIC:
        raise ValueError("Artifact manifest magic/version is invalid.")
    offset += len(_MAGIC)
    count = _COUNT.unpack_from(payload, offset)[0]
    offset += _COUNT.size
    if not 1 <= count <= MAX_ARTIFACT_FILES:
        raise ValueError("Artifact manifest file count is invalid.")

    files: dict[str, str] = {}
    previous_path: str | None = None
    total_bytes = 0
    for _ in range(count):
        if len(payload) - offset < _LENGTHS.size:
            raise ValueError("Artifact manifest is truncated.")
        path_size, content_size = _LENGTHS.unpack_from(payload, offset)
        offset += _LENGTHS.size
        if not 1 <= path_size <= MAX_ARTIFACT_PATH_BYTES:
            raise ValueError("Artifact manifest path length is invalid.")
        if content_size > MAX_ARTIFACT_FILE_BYTES:
            raise ValueError("Artifact manifest file length is invalid.")
        field_size = path_size + content_size
        if field_size > len(payload) - offset:
            raise ValueError("Artifact manifest field is truncated.")
        path_bytes = payload[offset:offset + path_size]
        offset += path_size
        content_bytes = payload[offset:offset + content_size]
        offset += content_size
        try:
            path = path_bytes.decode("utf-8")
            content = content_bytes.decode("utf-8")
        except UnicodeDecodeError as error:
            raise ValueError("Artifact manifest contains invalid UTF-8.") from error
        if previous_path is not None and path <= previous_path:
            raise ValueError("Artifact manifest paths are not uniquely sorted.")
        previous_path = path
        files[path] = content
        total_bytes += path_size + content_size
        if total_bytes > MAX_ARTIFACT_TOTAL_BYTES:
            raise ValueError("Artifact manifest exceeds the decoded size limit.")

    if offset != len(payload):
        raise ValueError("Artifact manifest contains trailing bytes.")
    actual_sha256 = artifact_sha256(files)
    if actual_sha256 != expected_sha256:
        raise ValueError("Artifact manifest digest does not match the expected artifact.")
    return files
