"""Fail-closed contract for isolated generated-project runtime QA.

The orchestration process deliberately has no in-process fallback. A dedicated
remote runner adapter must be supplied before generated code can be published.
"""
from __future__ import annotations

import hashlib
from collections.abc import Mapping

from sandbox_broker_protocol import QATerminalResult


class IsolatedQAUnavailable(RuntimeError):
    """Raised when no independently isolated QA execution service is configured."""


def artifact_sha256(files: dict[str, str]) -> str:
    """Hash a deterministic, unambiguous representation of all project files."""
    if not isinstance(files, dict) or not files:
        raise ValueError("Generated project artifact is empty or invalid.")
    digest = hashlib.sha256()
    for path, content in sorted(files.items()):
        if (
            not isinstance(path, str)
            or not path
            or path.startswith("/")
            or "\\" in path
            or any(part in {"", ".", ".."} for part in path.split("/"))
            or not isinstance(content, str)
        ):
            raise ValueError("Generated project artifact contains an invalid path or file.")
        path_bytes = path.encode("utf-8")
        content_bytes = content.encode("utf-8")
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
    """Accept only a strict, secret-free proof for the exact artifact and clean worker."""
    try:
        proof = QATerminalResult.from_mapping(result)
    except (TypeError, ValueError) as error:
        raise ValueError(f"Isolated QA proof is invalid: {error}") from error
    expected_digest = artifact_sha256(files)
    if proof.status != "PASSED":
        raise ValueError("Isolated QA did not return PASSED.")
    if proof.artifact_sha256 != expected_digest:
        raise ValueError("Isolated QA artifact digest does not match the project being published.")
