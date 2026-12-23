"""Restart-safe preparation of exact Gemini sandbox-repair output.

This module performs read-only recovery of the original immutable source and
persists the bounded Gemini output before any repair publish operation can be
planned. It does not publish code, run sandbox, reserve tokens, or deploy.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from github_atomic_publish import build_github_file_manifest
from provider_operation_runtime import execute_fenced_provider_operation
from sandbox_repair import (
    build_sandbox_repair_context,
    normalize_sandbox_repair_files,
    sandbox_repair_operation_key,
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



async def publish_sandbox_repair_overlay(
    order,
    *,
    repair_state: dict[str, Any],
    complete_project_files: dict[str, str],
    writer,
    submit_publish: Callable[[str, str], Awaitable[dict[str, Any]]],
    reconcile_branch: Callable[[str], Awaitable[dict[str, Any] | None]],
    verify_commit: Callable[[str, str], Awaitable[dict[str, Any] | None]],
    save_order: Callable[[], Awaitable[None]],
) -> dict[str, Any]:
    """Publish one exact repair overlay through the durable fenced operation ledger.

    The exact Gemini output must already be persisted on the order. The
    provider-operation key and fingerprint are attempt-specific. Ambiguous
    submissions are reconciled read-only and are never blindly repeated.
    """
    repository = repair_state.get("repository")
    branch = repair_state.get("branch")
    root_dir = repair_state.get("root_dir")
    attempt = repair_state.get("attempt")
    source_sha = repair_state.get("source_commit_sha")
    overlay = repair_state.get("output_files")
    fingerprint = repair_state.get("publish_fingerprint")
    if (
        not isinstance(repository, str)
        or not isinstance(branch, str)
        or not isinstance(root_dir, str)
        or isinstance(attempt, bool)
        or not isinstance(attempt, int)
        or not isinstance(source_sha, str)
        or not isinstance(overlay, dict)
        or not isinstance(fingerprint, str)
    ):
        raise SandboxRepairPreparationError("persisted repair publish identity is incomplete")

    normalized_overlay = normalize_sandbox_repair_files(overlay)
    expected_fingerprint, normalized_overlay = sandbox_repair_publish_fingerprint(
        repository=repository,
        branch=branch,
        root_dir=root_dir,
        attempt=attempt,
        source_commit_sha=source_sha,
        files=normalized_overlay,
    )
    if expected_fingerprint != fingerprint:
        raise SandboxRepairPreparationError("persisted repair output fingerprint does not match")

    if (
        not isinstance(complete_project_files, dict)
        or any(not isinstance(name, str) or not isinstance(value, str)
               for name, value in complete_project_files.items())
        or complete_project_files.get("main.py") != normalized_overlay["main.py"]
        or complete_project_files.get("requirements.txt") != normalized_overlay["requirements.txt"]
    ):
        raise SandboxRepairPreparationError("complete project does not contain the exact repair overlay")

    operation_key = sandbox_repair_operation_key(root_dir, branch, attempt)
    commit_message = f"Grox: repair project for order #{order.order_id} attempt {attempt}"
    provider_identity = {
        "repository": repository,
        "branch": branch,
        "root_dir": root_dir,
        "attempt": attempt,
        "source_commit_sha": source_sha,
        "file_manifest": build_github_file_manifest(root_dir, complete_project_files),
    }

    async def submit():
        return await submit_publish(commit_message, source_sha)

    async def reconcile():
        return await reconcile_branch(commit_message)

    evidence = await execute_fenced_provider_operation(
        writer,
        order_id=order.order_id,
        operation_key=operation_key,
        provider="github",
        operation_kind="publish_repository",
        provider_identity=provider_identity,
        fingerprint_version="sha256-json-v1",
        request_fingerprint=fingerprint,
        submit=submit,
        reconcile=reconcile,
    )
    commit_sha = evidence.get("commit") if isinstance(evidence, dict) else None
    if (
        not isinstance(commit_sha, str)
        or len(commit_sha) != 40
        or any(char not in "0123456789abcdef" for char in commit_sha)
        or commit_sha == source_sha
    ):
        raise SandboxRepairPreparationError("fenced repair publish returned no valid new commit SHA")

    verified = await verify_commit(commit_message, commit_sha)
    if (
        not isinstance(verified, dict)
        or verified.get("commit") != commit_sha
        or verified.get("parent") != source_sha
    ):
        raise SandboxRepairPreparationError(
            "immutable GitHub repair commit does not prove the exact source overlay"
        )

    order.sandbox_repair_commit_sha = commit_sha
    order.project_commit_sha = commit_sha
    order.sandbox_status = "PENDING"
    order.sandbox_run_id = None
    order.sandbox_run_attempt = None
    order.sandbox_commit_sha = commit_sha
    order.container_image_ref = None
    order.container_image_digest = None
    await save_order()
    return {
        **verified,
        "commit": commit_sha,
        "operation_key": operation_key,
        "commit_message": commit_message,
    }
