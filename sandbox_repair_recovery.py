"""Deterministic, fail-closed restart decisions for sandbox repair orchestration.

This module has no provider or database side effects. The caller must persist
repair output before creating a publish operation and must use the fenced
provider-operation runtime for every external write.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any


_SHA_RE = re.compile(r"[0-9a-f]{40}")
_OPERATION_STATES = {
    None,
    "PLANNED",
    "SUBMISSION_POSSIBLE",
    "OUTCOME_UNKNOWN",
    "REJECTED_NO_EFFECT",
    "CONFIRMED",
}


class SandboxRepairRecoveryError(RuntimeError):
    """Persisted repair evidence cannot safely authorize another action."""


@dataclass(frozen=True)
class SandboxRepairRecoveryDecision:
    action: str
    reason: str


def decide_sandbox_repair_recovery(
    *,
    repair_state: dict[str, Any] | None,
    publish_operation_state: str | None,
    publish_operation_key: str | None,
    publish_operation_fingerprint: str | None,
    publish_operation_result: dict[str, Any] | None,
    output_files_persisted: bool,
    project_commit_sha: str | None,
    sandbox_status: str | None,
    sandbox_commit_sha: str | None,
) -> SandboxRepairRecoveryDecision:
    """Choose exactly one restart action without repeating an uncertain write.

    Actions:
      - no_repair: no repair snapshot exists;
      - generate_repair: the immutable source/diagnostic snapshot is prepared,
        and no GitHub publish operation has been created;
      - plan_publish: the exact repaired output is durable but the provider
        operation has not yet been created; planning it is safe;
      - publish_repair: a durable repaired-file snapshot exists and its
        provider operation is still PLANNED;
      - reconcile_publish: submission may have reached GitHub; never resubmit;
      - run_sandbox: the exact repair commit is confirmed but lacks matching
        successful sandbox evidence;
      - complete: the exact repair commit has successful sandbox evidence;
      - stop: evidence is partial, contradictory, or ambiguous.
    """
    if publish_operation_state not in _OPERATION_STATES:
        return SandboxRepairRecoveryDecision("stop", "unknown provider operation state")

    if repair_state is None:
        if (
            publish_operation_state is not None
            or output_files_persisted
        ):
            return SandboxRepairRecoveryDecision(
                "stop", "provider operation or repair output exists without a repair source snapshot"
            )
        return SandboxRepairRecoveryDecision("no_repair", "no durable repair attempt exists")

    if not isinstance(repair_state, dict):
        return SandboxRepairRecoveryDecision("stop", "repair snapshot is not an object")

    phase = repair_state.get("phase")
    attempt = repair_state.get("attempt")
    source_sha = repair_state.get("source_commit_sha")
    operation_key = repair_state.get("operation_key")
    fingerprint = repair_state.get("request_fingerprint")
    publish_fingerprint = repair_state.get("publish_fingerprint")
    if (
        phase not in {"prepared", "published"}
        or isinstance(attempt, bool)
        or not isinstance(attempt, int)
        or attempt not in {1, 2}
        or not isinstance(source_sha, str)
        or not _SHA_RE.fullmatch(source_sha)
        or not isinstance(operation_key, str)
        or not operation_key
        or not isinstance(fingerprint, str)
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", fingerprint)
        or (
            publish_fingerprint is not None
            and (
                not isinstance(publish_fingerprint, str)
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", publish_fingerprint)
            )
        )
    ):
        return SandboxRepairRecoveryDecision("stop", "repair snapshot identity is incomplete or invalid")

    if output_files_persisted != isinstance(publish_fingerprint, str):
        return SandboxRepairRecoveryDecision(
            "stop", "durable repaired-output snapshot and publish fingerprint are inconsistent"
        )

    if phase == "prepared":
        if project_commit_sha != source_sha:
            return SandboxRepairRecoveryDecision(
                "stop", "prepared repair no longer points at its exact source commit"
            )
        if publish_operation_state is None:
            if publish_operation_key is not None or publish_operation_fingerprint is not None:
                return SandboxRepairRecoveryDecision(
                    "stop", "publish identity exists without its provider operation"
                )
            if output_files_persisted:
                return SandboxRepairRecoveryDecision(
                    "plan_publish",
                    "exact repaired output is durable; create its fenced provider operation without regenerating code",
                )
            diagnostic = repair_state.get("diagnostic")
            if (
                not isinstance(diagnostic, dict)
                or diagnostic.get("source_commit_sha") != source_sha
                or isinstance(diagnostic.get("artifact_id"), bool)
                or not isinstance(diagnostic.get("artifact_id"), int)
                or diagnostic.get("artifact_id") <= 0
                or isinstance(diagnostic.get("workflow_run_id"), bool)
                or not isinstance(diagnostic.get("workflow_run_id"), int)
                or diagnostic.get("workflow_run_id") <= 0
                or isinstance(diagnostic.get("run_attempt"), bool)
                or not isinstance(diagnostic.get("run_attempt"), int)
                or diagnostic.get("run_attempt") <= 0
                or isinstance(diagnostic.get("exit_code"), bool)
                or not isinstance(diagnostic.get("exit_code"), int)
                or diagnostic.get("exit_code") == 0
                or diagnostic.get("truncated") is not False
                or not isinstance(diagnostic.get("diagnostic_tail"), str)
                or not diagnostic.get("diagnostic_tail").strip()
                or len(diagnostic.get("diagnostic_tail")) > 8_000
                or any(
                    ord(char) < 32 and char not in "\\n\\r\\t"
                    for char in diagnostic.get("diagnostic_tail", "")
                )
            ):
                return SandboxRepairRecoveryDecision(
                    "stop",
                    "exact untruncated sandbox diagnostics are required before Gemini repair generation",
                )
            return SandboxRepairRecoveryDecision(
                "generate_repair", "restore exact source and diagnostics before generating"
            )
        if (
            not output_files_persisted
            or not isinstance(publish_fingerprint, str)
            or publish_operation_key != operation_key
            or publish_operation_fingerprint != publish_fingerprint
        ):
            return SandboxRepairRecoveryDecision(
                "stop", "provider operation does not match the durable exact-output publish fingerprint"
            )
        if publish_operation_state == "PLANNED":
            if not output_files_persisted:
                return SandboxRepairRecoveryDecision(
                    "stop", "publish intent exists but repaired files were not durably saved"
                )
            return SandboxRepairRecoveryDecision(
                "publish_repair", "durable repaired files and planned operation are available"
            )
        if publish_operation_state in {"SUBMISSION_POSSIBLE", "OUTCOME_UNKNOWN"}:
            return SandboxRepairRecoveryDecision(
                "reconcile_publish", "GitHub may have accepted the repair; do not resubmit"
            )
        if publish_operation_state == "CONFIRMED":
            return SandboxRepairRecoveryDecision(
                "reconcile_publish",
                "publish is confirmed but the durable repair phase is stale; reconcile the exact branch and commit before advancing state",
            )
        return SandboxRepairRecoveryDecision(
            "stop", "prepared repair has an incompatible or terminal publish operation state"
        )

    repair_sha = repair_state.get("commit_sha")
    if (
        not isinstance(repair_sha, str)
        or not _SHA_RE.fullmatch(repair_sha)
        or repair_sha == source_sha
        or project_commit_sha != repair_sha
    ):
        return SandboxRepairRecoveryDecision(
            "stop", "published repair SHA does not match the durable order identity"
        )
    if (
        not output_files_persisted
        or not isinstance(publish_fingerprint, str)
        or publish_operation_key != operation_key
        or publish_operation_fingerprint != publish_fingerprint
    ):
        return SandboxRepairRecoveryDecision(
            "stop", "provider operation does not match the published exact-output fingerprint"
        )
    if publish_operation_state in {"SUBMISSION_POSSIBLE", "OUTCOME_UNKNOWN"}:
        return SandboxRepairRecoveryDecision(
            "reconcile_publish", "published phase still has an unresolved provider operation"
        )
    if publish_operation_state != "CONFIRMED":
        return SandboxRepairRecoveryDecision(
            "stop", "published repair lacks a confirmed fenced GitHub operation"
        )
    if (
        not isinstance(publish_operation_result, dict)
        or publish_operation_result.get("commit") != repair_sha
    ):
        return SandboxRepairRecoveryDecision(
            "stop", "confirmed provider evidence does not prove the exact repair commit"
        )
    if (
        sandbox_status == "PASSED"
        and sandbox_commit_sha == repair_sha
    ):
        return SandboxRepairRecoveryDecision(
            "complete", "successful sandbox evidence matches the exact repair commit"
        )
    return SandboxRepairRecoveryDecision(
        "run_sandbox", "repair commit is confirmed but exact successful sandbox evidence is absent"
    )
