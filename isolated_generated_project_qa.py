"""Fail-closed contract for isolated generated-project runtime QA.

The orchestration process deliberately has no in-process fallback. A dedicated
remote runner adapter must be supplied before generated code can be published.
The result validator below checks structure and artifact binding only; it does
not authenticate a broker, worker, supervisor, or provider-side cleanup receipt.
A future adapter must verify authenticated provenance and bind the receipt to
the exact job, tenant, attempt, worker identity, and artifact before returning it.
"""
from __future__ import annotations

import hashlib
import unicodedata
from collections.abc import Mapping

MAX_ARTIFACT_FILES = 500
MAX_ARTIFACT_PATH_BYTES = 1024
MAX_ARTIFACT_FILE_BYTES = 1024 * 1024
MAX_ARTIFACT_TOTAL_BYTES = 8 * 1024 * 1024

from sandbox_broker_protocol import QATerminalResult


class IsolatedQAUnavailable(RuntimeError):
    """Raised when no independently isolated QA execution service is configured."""


def artifact_sha256(files: dict[str, str]) -> str:
    """Hash a deterministic, unambiguous representation of all project files."""
    if not isinstance(files, dict) or not files:
        raise ValueError("Generated project artifact is empty or invalid.")
    # Validate keys before sorting: mixed or non-string keys must produce
    # a controlled validation error, not an incidental TypeError from Python's
    # ordering implementation.
    entries = list(files.items())
    if len(entries) > MAX_ARTIFACT_FILES:
        raise ValueError("Generated project artifact contains too many files.")
    if any(not isinstance(path, str) for path, _ in entries):
        raise ValueError("Generated project artifact contains an invalid path or file.")
    digest = hashlib.sha256()
    seen_paths: set[str] = set()
    total_bytes = 0
    for path, content in sorted(entries, key=lambda item: item[0]):
        if not isinstance(path, str):
            raise ValueError("Generated project artifact contains an invalid path or file.")
        try:
            path_bytes = path.encode("utf-8")
        except UnicodeEncodeError as error:
            raise ValueError(
                "Generated project artifact contains invalid Unicode text."
            ) from error
        if len(path_bytes) > MAX_ARTIFACT_PATH_BYTES:
            raise ValueError("Generated project artifact contains an overlong path.")
        if (
            not path
            or path.startswith("/")
            or "\\" in path
            or ":" in path
            or unicodedata.normalize("NFC", path) != path
            or any(
                part in {"", ".", ".."}
                or part.endswith((".", " "))
                or part.split(".", 1)[0].upper() in {
                    "CON", "PRN", "AUX", "NUL",
                    *(f"COM{index}" for index in range(1, 10)),
                    *(f"LPT{index}" for index in range(1, 10)),
                }
                for part in path.split("/")
            )
            or any(
                unicodedata.category(character) in {"Cc", "Cf"}
                for character in path
            )
            or not isinstance(content, str)
        ):
            raise ValueError("Generated project artifact contains an invalid path or file.")
        canonical_path = path.casefold()
        if canonical_path in seen_paths:
            raise ValueError("Generated project artifact contains colliding paths.")
        path_parts = path.split("/")
        for index in range(1, len(path_parts)):
            parent_path = "/".join(path_parts[:index]).casefold()
            if parent_path in seen_paths:
                raise ValueError("Generated project artifact contains a file/directory conflict.")
        if any(
            existing.startswith(canonical_path + "/")
            for existing in seen_paths
        ):
            raise ValueError("Generated project artifact contains a file/directory conflict.")
        seen_paths.add(canonical_path)
        # UTF-8 uses at least one byte per code point. Reject by character
        # count before encoding so an oversized input cannot force a large
        # temporary bytes allocation before the byte-size limit is checked.
        if len(content) > MAX_ARTIFACT_FILE_BYTES:
            raise ValueError("Generated project artifact contains an oversized file.")
        try:
            content_bytes = content.encode("utf-8")
        except UnicodeEncodeError as error:
            raise ValueError(
                "Generated project artifact contains invalid Unicode text."
            ) from error
        if len(content_bytes) > MAX_ARTIFACT_FILE_BYTES:
            raise ValueError("Generated project artifact contains an oversized file.")
        total_bytes += len(path_bytes) + len(content_bytes)
        if total_bytes > MAX_ARTIFACT_TOTAL_BYTES:
            raise ValueError("Generated project artifact exceeds the total size limit.")
        digest.update(len(path_bytes).to_bytes(8, "big"))
        digest.update(path_bytes)
        digest.update(len(content_bytes).to_bytes(8, "big"))
        digest.update(content_bytes)
    return digest.hexdigest()


async def run_isolated_generated_project_qa(
    files: dict[str, str],
    *,
    platform: str,
) -> dict:
    """Fail closed until a separately isolated runner adapter is implemented."""
    artifact_sha256(files)
    if platform != "Discord":
        raise IsolatedQAUnavailable("No isolated QA profile is configured for this platform.")
    raise IsolatedQAUnavailable(
        "Dedicated isolated QA runner is not configured; generated project publication is blocked."
    )


def verify_isolated_qa_result(files: dict[str, str], result: Mapping) -> None:
    """Validate shape/digest, then refuse unauthenticated results.

    No authenticated broker/worker/provider receipt verifier is wired yet. A
    structurally valid mapping with boolean claims is not evidence, so this
    function deliberately never authorizes publication until that verifier
    exists and binds the receipt to the exact job, tenant, attempt, worker,
    lease revision, artifact, and provider cleanup receipt.
    """
    try:
        proof = QATerminalResult.from_mapping(result)
    except (TypeError, ValueError) as error:
        raise ValueError(str(error)) from error
    expected_digest = artifact_sha256(files)
    if proof.status != "PASSED":
        raise ValueError("Isolated QA did not return PASSED.")
    if proof.artifact_sha256 != expected_digest:
        raise ValueError("Isolated QA artifact digest does not match the project being published.")
    raise IsolatedQAUnavailable(
        "Authenticated Worker and provider cleanup receipt verification is not configured; publication is blocked."
    )
