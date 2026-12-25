"""Bounded, integrity-checked persistence for initial Gemini project output."""
from __future__ import annotations

import hashlib
import json
import re


SNAPSHOT_VERSION = 1
MAX_SNAPSHOT_BYTES = 160_000
MAX_FILE_BYTES = 96_000
MAX_FILES = 4
_ALLOWED_FILES = frozenset({"main.py", "requirements.txt", "README.md", ".gitignore"})


def _canonical_json(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _task_fingerprint(order_id: int, task: str) -> str:
    if isinstance(order_id, bool) or not isinstance(order_id, int) or order_id <= 0:
        raise ValueError("order_id must be a positive integer")
    if not isinstance(task, str) or not task.strip() or len(task) > 12_000:
        raise ValueError("task is missing or exceeds the supported limit")
    identity = {"order_id": order_id, "task": task}
    try:
        canonical_identity = _canonical_json(identity)
    except UnicodeEncodeError as error:
        raise ValueError("task is not valid UTF-8 text") from error
    return hashlib.sha256(canonical_identity).hexdigest()


def encode_initial_project_snapshot(order_id: int, task: str, files: object) -> str:
    """Serialize only the complete known generated-file set under a strict byte cap."""
    task_sha256 = _task_fingerprint(order_id, task)
    if not isinstance(files, dict) or set(files) != _ALLOWED_FILES or len(files) > MAX_FILES:
        raise ValueError("initial project snapshot has an incomplete or unexpected file set")
    normalized = {}
    total_file_bytes = 0
    for name, content in files.items():
        if not isinstance(name, str) or name not in _ALLOWED_FILES:
            raise ValueError("initial project snapshot contains an unsupported filename")
        if not isinstance(content, str) or not content:
            raise ValueError("initial project snapshot contains an empty or non-text file")
        try:
            encoded = content.encode("utf-8")
        except UnicodeEncodeError as error:
            raise ValueError("initial project snapshot file is not valid UTF-8") from error
        if len(encoded) > MAX_FILE_BYTES:
            raise ValueError("initial project snapshot file exceeds its byte limit")
        total_file_bytes += len(encoded)
        normalized[name] = content
    if total_file_bytes > MAX_SNAPSHOT_BYTES:
        raise ValueError("initial project snapshot exceeds its total byte limit")

    files_sha256 = hashlib.sha256(_canonical_json(normalized)).hexdigest()
    envelope = {
        "version": SNAPSHOT_VERSION,
        "order_id": order_id,
        "task_sha256": task_sha256,
        "files_sha256": files_sha256,
        "files": normalized,
    }
    serialized = _canonical_json(envelope).decode("utf-8")
    if len(serialized.encode("utf-8")) > MAX_SNAPSHOT_BYTES:
        raise ValueError("serialized initial project snapshot exceeds its byte limit")
    return serialized


def decode_initial_project_snapshot(
    serialized: object, *, order_id: int, task: str
) -> dict[str, str]:
    """Restore a snapshot only when version, order, task and content digest match."""
    if not isinstance(serialized, str) or not serialized:
        raise ValueError("initial project snapshot is missing")
    try:
        serialized_size = len(serialized.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise ValueError("initial project snapshot is not valid UTF-8") from error
    if serialized_size > MAX_SNAPSHOT_BYTES:
        raise ValueError("initial project snapshot exceeds its byte limit")

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("initial project snapshot contains duplicate JSON keys")
            result[key] = value
        return result

    try:
        envelope = json.loads(serialized, object_pairs_hook=unique_object)
    except (TypeError, json.JSONDecodeError, RecursionError) as error:
        raise ValueError("initial project snapshot is not valid JSON") from error
    if not isinstance(envelope, dict) or set(envelope) != {
        "version", "order_id", "task_sha256", "files_sha256", "files"
    }:
        raise ValueError("initial project snapshot envelope is malformed")
    if (
        isinstance(envelope["version"], bool)
        or not isinstance(envelope["version"], int)
        or envelope["version"] != SNAPSHOT_VERSION
        or isinstance(envelope["order_id"], bool)
        or not isinstance(envelope["order_id"], int)
        or envelope["order_id"] != order_id
        or not isinstance(envelope["task_sha256"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", envelope["task_sha256"])
        or not isinstance(envelope["files_sha256"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", envelope["files_sha256"])
    ):
        raise ValueError("initial project snapshot identity or version is invalid")
    expected_task_sha256 = _task_fingerprint(order_id, task)
    if envelope["task_sha256"] != expected_task_sha256:
        raise ValueError("initial project snapshot belongs to a different order task")

    files = envelope["files"]
    if not isinstance(files, dict) or set(files) != _ALLOWED_FILES or len(files) > MAX_FILES:
        raise ValueError("initial project snapshot file manifest is incomplete")
    total_file_bytes = 0
    for name, content in files.items():
        if name not in _ALLOWED_FILES or not isinstance(content, str) or not content:
            raise ValueError("initial project snapshot contains invalid file data")
        try:
            file_size = len(content.encode("utf-8"))
        except UnicodeEncodeError as error:
            raise ValueError("initial project snapshot file is not valid UTF-8") from error
        if file_size > MAX_FILE_BYTES:
            raise ValueError("initial project snapshot file exceeds its byte limit")
        total_file_bytes += file_size
    if total_file_bytes > MAX_SNAPSHOT_BYTES:
        raise ValueError("initial project snapshot exceeds its total byte limit")
    actual_files_sha256 = hashlib.sha256(_canonical_json(files)).hexdigest()
    if actual_files_sha256 != envelope["files_sha256"]:
        raise ValueError("initial project snapshot content digest does not match")
    return dict(files)
