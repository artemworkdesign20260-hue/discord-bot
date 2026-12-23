"""Restart-safe preparation of exact Gemini sandbox-repair output.

This module performs read-only recovery of the original immutable source and
persists the bounded Gemini output before any repair publish operation can be
planned. It does not publish code, run sandbox, reserve tokens, or deploy.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from sandbox_repair import (
    build_sandbox_repair_context,
    normalize_sandbox_repair_files,
    sandbox_repair_publish_fingerprint,
    serialize_sandbox_repair_files,
)


class SandboxRepairPreparationError(RuntimeError):
    """The original source or repair-generation evidence is not trustworthy."""


async def prepare_sandbox_repair_output(
    order,
    *,
    repair_state: dict[str, Any],
    repository: str,
    branch: str,
    root_dir: str,
    original_publish_operation,
    source_commit_message: str,
    fetch_source_files: Callable[[dict[str, str], str, str], Awaitable[dict | None]],
    generate_project: Callable[[dict[str, Any]], Awaitable[dict[str, str]]],
    save_order: Callable[[], Awaitable[None]],
) -> dict[str, str]:
    """Restore the exact failed source, generate once, and persist exact output.

    The caller must invoke this under the live order lease. An existing durable
    output is reused without another Gemini request. No provider write is made.
    """
    source_sha = repair_state.get("source_commit_sha")
    attempt = repair_state.get("attempt")
    if (
        not isinstance(source_sha, str)
        or len(source_sha) != 40
        or any(char not in "0123456789abcdef" for char in source_sha)
        or isinstance(attempt, bool)
        or not isinstance(attempt, int)
        or attempt not in {1, 2}
    ):
        raise SandboxRepairPreparationError("persisted repair source identity is invalid")

    if (
        original_publish_operation is None
        or getattr(original_publish_operation, "provider", None) != "github"
        or getattr(original_publish_operation, "operation_kind", None) != "publish_repository"
        or getattr(original_publish_operation, "state", None) != "CONFIRMED"
    ):
        raise SandboxRepairPreparationError("original GitHub publish is not durably confirmed")

    identity = getattr(original_publish_operation, "provider_identity", None)
    result = getattr(original_publish_operation, "result", None)
    if (
        not isinstance(source_commit_message, str)
        or not source_commit_message.strip()
    ):
        raise SandboxRepairPreparationError("source commit message is invalid")
    if (
        not isinstance(identity, dict)
        or identity.get("repository") != repository
        or identity.get("branch") != branch
        or identity.get("root_dir") != root_dir
        or not isinstance(identity.get("file_manifest"), dict)
        or not identity["file_manifest"]
        or not isinstance(result, dict)
        or result.get("commit") != source_sha
        or getattr(order, "project_commit_sha", None) not in {source_sha, getattr(order, "sandbox_repair_commit_sha", None)}
    ):
        raise SandboxRepairPreparationError("original GitHub publish identity does not match repair source")

    manifest = identity["file_manifest"]
    if any(
        not isinstance(path, str)
        or not isinstance(sha, str)
        or len(sha) != 40
        or any(char not in "0123456789abcdef" for char in sha)
        for path, sha in manifest.items()
    ):
        raise SandboxRepairPreparationError("original GitHub file manifest is invalid")

    recovered = await fetch_source_files(
        manifest, source_sha, source_commit_message
    )
    if (
        not isinstance(recovered, dict)
        or recovered.get("commit") != source_sha
        or not isinstance(recovered.get("files"), dict)
    ):
        raise SandboxRepairPreparationError("exact original GitHub source could not be restored")

    source_runtime = {
        name: recovered["files"].get(name)
        for name in ("main.py", "requirements.txt")
    }
    if source_runtime != repair_state.get("files"):
        raise SandboxRepairPreparationError(
            "persisted repair snapshot differs from the original immutable source"
        )

    existing_output = repair_state.get("output_files")
    if existing_output is not None:
        return normalize_sandbox_repair_files(existing_output)

    diagnostic = repair_state.get("diagnostic")
    context = build_sandbox_repair_context(
        source_commit_sha=source_sha,
        files=source_runtime,
        diagnostic=diagnostic,
    )
    generated = await generate_project(context)
    if not isinstance(generated, dict):
        raise SandboxRepairPreparationError("Gemini repair did not return a project file map")
    runtime_output = {
        name: generated[name]
        for name in ("main.py", "requirements.txt")
        if name in generated
    }
    normalized_output = normalize_sandbox_repair_files(runtime_output)
    publish_fingerprint, normalized_output = sandbox_repair_publish_fingerprint(
        repository=repository,
        branch=branch,
        root_dir=root_dir,
        attempt=attempt,
        source_commit_sha=source_sha,
        files=normalized_output,
    )

    # Persist the complete exact output before any provider-operation planning.
    order.sandbox_repair_output_files_json = serialize_sandbox_repair_files(
        normalized_output
    )
    order.sandbox_repair_publish_fingerprint = publish_fingerprint
    await save_order()
    return normalized_output
