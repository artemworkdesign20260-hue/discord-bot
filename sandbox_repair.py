"""Safe, deterministic primitives for bounded sandbox repair attempts.

This module deliberately contains no provider calls. The orchestration layer must
persist the normalized file set before planning the corresponding GitHub operation.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Mapping


MAX_SANDBOX_REPAIR_ATTEMPTS = 2
MAX_SANDBOX_REPAIR_FILE_CHARS = 48_000
MAX_SANDBOX_REPAIR_TOTAL_CHARS = 53_000
_ALLOWED_REPAIR_FILES = frozenset({"main.py", "requirements.txt"})
_SHA_RE = re.compile(r"[0-9a-f]{40}")


def normalize_sandbox_repair_files(files: Mapping[str, str]) -> dict[str, str]:
    """Accept only the bounded source/dependency pair used by repair prompts."""
    if not isinstance(files, Mapping) or set(files) != _ALLOWED_REPAIR_FILES:
        raise ValueError("Sandbox repair must contain exactly main.py and requirements.txt.")
    normalized: dict[str, str] = {}
    total = 0
    for name in sorted(_ALLOWED_REPAIR_FILES):
        content = files[name]
        limit = MAX_SANDBOX_REPAIR_FILE_CHARS if name == "main.py" else 5_000
        if not isinstance(content, str) or not content.strip() or len(content) > limit:
            raise ValueError(f"Sandbox repair file {name} is empty or exceeds its limit.")
        if "\x00" in content:
            raise ValueError(f"Sandbox repair file {name} contains a NUL character.")
        normalized[name] = content
        total += len(content)
    if total > MAX_SANDBOX_REPAIR_TOTAL_CHARS:
        raise ValueError("Sandbox repair files exceed the combined size limit.")
    return normalized


def sandbox_repair_operation_key(root_dir: str, branch: str, attempt: int) -> str:
    """Return a stable, attempt-specific provider operation identity."""
    if (
        not isinstance(root_dir, str)
        or not re.fullmatch(r"generated_projects/order_[0-9]+_[0-9a-f]{6}", root_dir)
        or not isinstance(branch, str)
        or not branch
        or len(branch) > 200
        or any(
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", part)
            or ".." in part
            or part.endswith(".")
            or part.endswith(".lock")
            for part in branch.split("/")
        )
        or isinstance(attempt, bool)
        or not isinstance(attempt, int)
        or not 1 <= attempt <= MAX_SANDBOX_REPAIR_ATTEMPTS
    ):
        raise ValueError("Sandbox repair operation identity is invalid.")
    return f"github_publish:{root_dir}:{branch}:repair:{attempt}"


def sandbox_repair_fingerprint(
    *,
    repository: str,
    branch: str,
    root_dir: str,
    attempt: int,
    source_commit_sha: str,
    files: Mapping[str, str],
) -> tuple[str, dict[str, str]]:
    """Bind the repair operation to exact source SHA, attempt, and file contents."""
    normalized = normalize_sandbox_repair_files(files)
    if (
        not isinstance(repository, str)
        or not re.fullmatch(
            r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/"
            r"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,98}[A-Za-z0-9])?",
            repository,
        )
    ):
        raise ValueError("Sandbox repair repository is invalid.")
    if not isinstance(source_commit_sha, str) or not _SHA_RE.fullmatch(source_commit_sha):
        raise ValueError("Sandbox repair source commit SHA is invalid.")
    operation_key = sandbox_repair_operation_key(root_dir, branch, attempt)
    payload = {
        "repository": repository,
        "branch": branch,
        "root_dir": root_dir,
        "attempt": attempt,
        "source_commit_sha": source_commit_sha,
        "files": {
            name: hashlib.sha256(content.encode("utf-8")).hexdigest()
            for name, content in sorted(normalized.items())
        },
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest(), normalized


def sandbox_repair_publish_fingerprint(
    *,
    repository: str,
    branch: str,
    root_dir: str,
    attempt: int,
    source_commit_sha: str,
    files: Mapping[str, str],
) -> tuple[str, dict[str, str]]:
    """Bind publication to the exact repaired output, not the source snapshot."""
    normalized = normalize_sandbox_repair_files(files)
    if (
        not isinstance(repository, str)
        or not re.fullmatch(
            r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/"
            r"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,98}[A-Za-z0-9])?",
            repository,
        )
    ):
        raise ValueError("Sandbox repair repository is invalid.")
    if not isinstance(source_commit_sha, str) or not _SHA_RE.fullmatch(source_commit_sha):
        raise ValueError("Sandbox repair source commit SHA is invalid.")
    sandbox_repair_operation_key(root_dir, branch, attempt)
    payload = {
        "purpose": "sandbox_repair_publish",
        "repository": repository,
        "branch": branch,
        "root_dir": root_dir,
        "attempt": attempt,
        "source_commit_sha": source_commit_sha,
        "output_files": {
            name: hashlib.sha256(content.encode("utf-8")).hexdigest()
            for name, content in sorted(normalized.items())
        },
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest(), normalized


def serialize_sandbox_repair_files(files: Mapping[str, str]) -> str:
    """Return a canonical, bounded JSON snapshot suitable for durable order state."""
    normalized = normalize_sandbox_repair_files(files)
    encoded = json.dumps(
        {"schema_version": 1, "files": normalized},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    if len(encoded) > MAX_SANDBOX_REPAIR_TOTAL_CHARS + 256:
        raise ValueError("Sandbox repair snapshot exceeds its storage limit.")
    return encoded


def deserialize_sandbox_repair_files(snapshot: str) -> dict[str, str]:
    """Validate a persisted repair snapshot before it is reused after a restart."""
    if (
        not isinstance(snapshot, str)
        or not snapshot
        or len(snapshot) > MAX_SANDBOX_REPAIR_TOTAL_CHARS + 256
    ):
        raise ValueError("Sandbox repair snapshot is missing or oversized.")
    try:
        payload = json.loads(snapshot)
    except (TypeError, ValueError) as error:
        raise ValueError("Sandbox repair snapshot is not valid JSON.") from error
    if (
        not isinstance(payload, dict)
        or set(payload) != {"schema_version", "files"}
        or payload.get("schema_version") != 1
        or isinstance(payload.get("schema_version"), bool)
    ):
        raise ValueError("Sandbox repair snapshot schema is unsupported.")
    files = normalize_sandbox_repair_files(payload.get("files"))
    # Reject non-canonical or duplicate-key JSON rather than silently accepting
    # a different byte representation for a durable operation payload.
    if serialize_sandbox_repair_files(files) != snapshot:
        raise ValueError("Sandbox repair snapshot is not canonical.")
    return files



def sanitize_sandbox_diagnostic_tail(tail: str) -> str:
    """Redact common credentials before diagnostic text is persisted anywhere."""
    if (
        not isinstance(tail, str)
        or len(tail) > 65_536
        or any(ord(char) < 32 and char not in "\n\r\t" for char in tail)
    ):
        raise ValueError("Sandbox diagnostic tail is invalid or exceeds its storage limit.")

    safe_tail = re.sub(
        r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+",
        r"\1[REDACTED]",
        tail,
    )
    safe_tail = re.sub(
        r"(?i)(authorization\s*[:=]\s*basic\s+)\S+",
        r"\1[REDACTED]",
        safe_tail,
    )
    safe_tail = re.sub(
        r"(?i)(authorization\s*[:=]\s*[A-Za-z][A-Za-z0-9_-]*\s+)\S+",
        r"\1[REDACTED]",
        safe_tail,
    )
    # Redact complete PEM/PGP private-key blocks and unfinished blocks at
    # the end of a diagnostic tail; a missing END marker must not leak key data.
    safe_tail = re.sub(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|\Z)",
        "[REDACTED_PRIVATE_KEY]",
        safe_tail,
        flags=re.IGNORECASE,
    )
    # Standalone JWTs are common in auth diagnostics and may not have a
    # recognizable provider prefix or an assignment such as access_token=.
    safe_tail = re.sub(
        r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?![A-Za-z0-9_-])",
        "[REDACTED_JWT]",
        safe_tail,
    )
    safe_tail = re.sub(
        r"(?i)\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}|sk_(?:live|test)_[A-Za-z0-9_-]{16,}|rk_(?:live|test)_[A-Za-z0-9_-]{16,}|whsec_[A-Za-z0-9_-]{16,}|gsk_[A-Za-z0-9_-]{20,}|AIza[0-9A-Za-z_-]{20,}|rnd_[A-Za-z0-9_-]{20,}|xox[baprs]-[A-Za-z0-9-]{10,})\b",
        "[REDACTED]",
        safe_tail,
    )
    safe_tail = re.sub(
        r"(?i)\b(?:mfa\.[A-Za-z0-9_-]{20,}|[A-Za-z0-9_-]{24}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{20,})\b",
        "[REDACTED_DISCORD_TOKEN]",
        safe_tail,
    )
    safe_tail = re.sub(r"\bAKIA[0-9A-Z]{16}\b", "[REDACTED_AWS_KEY]", safe_tail)
    def _replace_secret_assignment(match):
        if match.group(2) is not None:
            return f'{match.group(1)}"[REDACTED]"'
        if match.group(3) is not None:
            return f"{match.group(1)}'[REDACTED]'"
        return f"{match.group(1)}[REDACTED]"

    safe_tail = re.sub(
        r"""(?i)([\"']?[A-Za-z0-9_.-]*(?:token|password|secret|api[_-]?key|private[_-]?key|access[_-]?key)[A-Za-z0-9_.-]*[\"']?\s*[:=]\s*)(?:\"((?:\\.|[^\"\\])*)\"|'((?:\\.|[^'\\])*)'|([^\s,;}]+))""",
        _replace_secret_assignment,
        safe_tail,
    )
    safe_tail = re.sub(
        r"([A-Za-z][A-Za-z0-9+.-]*://)[^/@\s]+@",
        r"\1[REDACTED]@",
        safe_tail,
    )
    return safe_tail


def build_sandbox_repair_context(
    *,
    source_commit_sha: str,
    files: Mapping[str, str],
    diagnostic: Mapping[str, object],
) -> dict[str, object]:
    """Build a bounded Gemini repair context from exact, matching sandbox evidence.

    Diagnostics are untrusted even after the sandbox workflow has sanitized them.
    Oversized logs are rejected rather than silently truncated because truncation
    could remove the failure cause or evidence needed to review the repair.
    """
    if not isinstance(source_commit_sha, str) or not _SHA_RE.fullmatch(source_commit_sha):
        raise ValueError("Sandbox repair source commit SHA is invalid.")
    normalized_files = normalize_sandbox_repair_files(files)
    if not isinstance(diagnostic, Mapping):
        raise ValueError("Sandbox repair diagnostics must be an object.")

    artifact_id = diagnostic.get("artifact_id")
    diagnostic_sha = diagnostic.get("source_commit_sha")
    run_id = diagnostic.get("workflow_run_id")
    run_attempt = diagnostic.get("run_attempt")
    exit_code = diagnostic.get("exit_code")
    truncated = diagnostic.get("truncated")
    tail = diagnostic.get("diagnostic_tail")
    if (
        diagnostic_sha != source_commit_sha
        or isinstance(artifact_id, bool) or not isinstance(artifact_id, int) or artifact_id <= 0
        or isinstance(run_id, bool) or not isinstance(run_id, int) or run_id <= 0
        or isinstance(run_attempt, bool) or not isinstance(run_attempt, int) or run_attempt <= 0
        or isinstance(exit_code, bool) or not isinstance(exit_code, int) or exit_code == 0
        or not isinstance(truncated, bool)
        or truncated
        or not isinstance(tail, str) or not tail.strip()
        or len(tail) > 8_000
        or any(ord(char) < 32 and char not in "\n\r\t" for char in tail)
    ):
        raise ValueError("Sandbox repair diagnostics are mismatched, truncated, or outside safe limits.")

    safe_tail = sanitize_sandbox_diagnostic_tail(tail)
    return {
        "commit_sha": source_commit_sha,
        "files": normalized_files,
        "diagnostic": {
            "artifact_id": artifact_id,
            "source_commit_sha": source_commit_sha,
            "workflow_run_id": run_id,
            "run_attempt": run_attempt,
            "exit_code": exit_code,
            "truncated": truncated,
            "diagnostic_tail": safe_tail,
        },
    }


def prepare_sandbox_repair_payload(
    *,
    repository: str,
    branch: str,
    root_dir: str,
    previous_attempt: int,
    source_commit_sha: str,
    files: Mapping[str, str],
) -> dict[str, object]:
    """Build the complete durable identity before any repair provider operation.

    The caller must persist every returned identity field in the order snapshot
    before asking the provider-operation ledger to authorize a GitHub write.
    """
    if (
        isinstance(previous_attempt, bool)
        or not isinstance(previous_attempt, int)
        or not 0 <= previous_attempt < MAX_SANDBOX_REPAIR_ATTEMPTS
    ):
        raise ValueError("Sandbox repair attempt budget is exhausted or invalid.")
    attempt = previous_attempt + 1
    fingerprint, normalized = sandbox_repair_fingerprint(
        repository=repository,
        branch=branch,
        root_dir=root_dir,
        attempt=attempt,
        source_commit_sha=source_commit_sha,
        files=files,
    )
    return {
        "attempt": attempt,
        "operation_key": sandbox_repair_operation_key(root_dir, branch, attempt),
        "files_json": serialize_sandbox_repair_files(normalized),
        "source_commit_sha": source_commit_sha,
        "request_fingerprint": fingerprint,
        "files": normalized,
    }



def sandbox_repair_diagnostic_fingerprint(diagnostic: Mapping[str, object]) -> str:
    """Fingerprint stable failure evidence, excluding run-specific metadata.

    Exact normalized diagnostic text is intentional: false positives could
    suppress a legitimate repair. Different runner/artifact IDs do not make
    an otherwise identical failure look new.
    """
    if not isinstance(diagnostic, Mapping):
        raise ValueError("Sandbox repair diagnostics must be an object.")
    tail = diagnostic.get("diagnostic_tail")
    exit_code = diagnostic.get("exit_code")
    if (
        isinstance(exit_code, bool) or not isinstance(exit_code, int) or exit_code == 0
        or not isinstance(tail, str) or not tail.strip() or len(tail) > 8_000
        or any(ord(char) < 32 and char not in "\n\r\t" for char in tail)
    ):
        raise ValueError("Sandbox repair diagnostic fingerprint input is invalid.")
    canonical = {
        "exit_code": exit_code,
        "diagnostic_tail": tail.replace("\r\n", "\n").replace("\r", "\n").rstrip(),
    }
    encoded = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()

def prepare_sandbox_repair_order_state(
    order,
    *,
    repository: str,
    branch: str,
    root_dir: str,
    source_commit_sha: str,
    files: Mapping[str, str],
    diagnostic: Mapping[str, object],
) -> dict[str, object]:
    """Persist a new bounded repair source snapshot on an order object.

    All inputs are validated and fingerprints are computed before mutating the
    order. The caller must save the order under its active lease before any
    Gemini or GitHub provider operation is started.
    """
    previous_attempt = getattr(order, "sandbox_repair_attempt", 0)
    if (
        isinstance(previous_attempt, bool)
        or not isinstance(previous_attempt, int)
        or not 0 <= previous_attempt < MAX_SANDBOX_REPAIR_ATTEMPTS
    ):
        raise ValueError("Sandbox repair attempt budget is exhausted or invalid.")
    if getattr(order, "project_commit_sha", None) != source_commit_sha:
        raise ValueError("Sandbox repair source SHA does not match the persisted project commit.")

    context = build_sandbox_repair_context(
        source_commit_sha=source_commit_sha,
        files=files,
        diagnostic=diagnostic,
    )
    diagnostic_fingerprint = sandbox_repair_diagnostic_fingerprint(context["diagnostic"])
    previous_diagnostic_fingerprint = getattr(order, "sandbox_repair_diagnostic_fingerprint", None)
    if previous_diagnostic_fingerprint is not None and (
        not isinstance(previous_diagnostic_fingerprint, str)
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", previous_diagnostic_fingerprint)
    ):
        raise ValueError("Persisted sandbox repair diagnostic fingerprint is invalid.")
    if previous_attempt > 0 and previous_diagnostic_fingerprint == diagnostic_fingerprint:
        raise ValueError("Sandbox repair stopped because the exact same diagnostic repeated.")
    payload = prepare_sandbox_repair_payload(
        repository=repository,
        branch=branch,
        root_dir=root_dir,
        previous_attempt=previous_attempt,
        source_commit_sha=source_commit_sha,
        files=context["files"],
    )

    # No order fields are changed until every source, diagnostic, and identity
    # check above has succeeded. A retry therefore cannot observe half a plan.
    order.sandbox_repair_attempt = payload["attempt"]
    order.sandbox_repair_operation_key = payload["operation_key"]
    order.sandbox_repair_files_json = payload["files_json"]
    order.sandbox_repair_source_commit_sha = payload["source_commit_sha"]
    order.sandbox_repair_request_fingerprint = payload["request_fingerprint"]
    order.sandbox_repair_commit_sha = None
    order.sandbox_repair_output_files_json = None
    order.sandbox_repair_publish_fingerprint = None
    order.sandbox_repair_diagnostic_fingerprint = diagnostic_fingerprint

    persisted_diagnostic = context["diagnostic"]
    order.sandbox_diagnostic_artifact_id = persisted_diagnostic["artifact_id"]
    order.sandbox_diagnostic_source_commit_sha = persisted_diagnostic["source_commit_sha"]
    order.sandbox_diagnostic_workflow_run_id = persisted_diagnostic["workflow_run_id"]
    order.sandbox_diagnostic_run_attempt = persisted_diagnostic["run_attempt"]
    order.sandbox_diagnostic_exit_code = persisted_diagnostic["exit_code"]
    order.sandbox_diagnostic_tail = persisted_diagnostic["diagnostic_tail"]
    order.sandbox_diagnostic_truncated = persisted_diagnostic["truncated"]
    return payload


def validate_sandbox_repair_order_state(order, *, repository: str) -> dict[str, object] | None:
    """Validate all persisted repair fields and restore the exact immutable plan.

    Returns None for a pristine order, otherwise returns the verified attempt
    plus its phase. Partial or contradictory state is rejected fail-closed.
    """
    attempt = getattr(order, "sandbox_repair_attempt", 0)
    fields = {
        "operation_key": getattr(order, "sandbox_repair_operation_key", None),
        "files_json": getattr(order, "sandbox_repair_files_json", None),
        "source_commit_sha": getattr(order, "sandbox_repair_source_commit_sha", None),
        "commit_sha": getattr(order, "sandbox_repair_commit_sha", None),
        "request_fingerprint": getattr(order, "sandbox_repair_request_fingerprint", None),
    }
    output_files_json = getattr(order, "sandbox_repair_output_files_json", None)
    output_fingerprint = getattr(order, "sandbox_repair_publish_fingerprint", None)
    if isinstance(attempt, bool) or not isinstance(attempt, int) or not 0 <= attempt <= MAX_SANDBOX_REPAIR_ATTEMPTS:
        raise ValueError("Persisted sandbox repair attempt is invalid.")
    if attempt == 0:
        if (
            any(value is not None for value in fields.values())
            or output_files_json is not None
            or output_fingerprint is not None
            or getattr(order, "sandbox_repair_diagnostic_fingerprint", None) is not None
        ):
            raise ValueError("Pristine sandbox repair state contains partial persisted fields.")
        # A failed sandbox run may persist diagnostics before a durable repair
        # snapshot is prepared. Never treat that order as pristine: doing so
        # would let recovery fall through to ordinary generation and discard
        # the exact failure evidence. The dedicated repair path must first
        # persist its immutable source snapshot and attempt identity.
        diagnostic_values = (
            getattr(order, "sandbox_diagnostic_artifact_id", None),
            getattr(order, "sandbox_diagnostic_source_commit_sha", None),
            getattr(order, "sandbox_diagnostic_workflow_run_id", None),
            getattr(order, "sandbox_diagnostic_run_attempt", None),
            getattr(order, "sandbox_diagnostic_exit_code", None),
            getattr(order, "sandbox_diagnostic_tail", None),
        )
        diagnostic_truncated = getattr(order, "sandbox_diagnostic_truncated", False)
        if any(value is not None for value in diagnostic_values) or diagnostic_truncated is not False:
            raise ValueError(
                "Persisted sandbox diagnostics exist without a durable repair snapshot."
            )
        return None
    if any(fields[name] is None for name in (
        "operation_key", "files_json", "source_commit_sha", "request_fingerprint"
    )):
        raise ValueError("Persisted sandbox repair state is incomplete.")
    if fields["commit_sha"] is not None and (
        not isinstance(fields["commit_sha"], str)
        or not _SHA_RE.fullmatch(fields["commit_sha"])
    ):
        raise ValueError("Persisted sandbox repair commit SHA is invalid.")
    if (
        fields["commit_sha"] is not None
        and fields["commit_sha"] == fields["source_commit_sha"]
    ):
        raise ValueError("Persisted sandbox repair commit must differ from its source commit.")
    expected_project_commit = (
        fields["commit_sha"]
        if fields["commit_sha"] is not None
        else fields["source_commit_sha"]
    )
    if (
        not isinstance(getattr(order, "project_commit_sha", None), str)
        or getattr(order, "project_commit_sha", None) != expected_project_commit
    ):
        raise ValueError(
            "Persisted sandbox repair phase does not match the order project commit."
        )
    if not isinstance(repository, str):
        raise ValueError("Persisted sandbox repair repository is unavailable.")
    branch = getattr(order, "project_branch", None)
    root_dir = getattr(order, "project_repo_path", None)
    restored = restore_sandbox_repair_payload(
        repository=repository,
        branch=branch,
        root_dir=root_dir,
        attempt=attempt,
        source_commit_sha=fields["source_commit_sha"],
        snapshot=fields["files_json"],
        expected_operation_key=fields["operation_key"],
        expected_fingerprint=fields["request_fingerprint"],
    )
    if output_files_json is None:
        if output_fingerprint is not None:
            raise ValueError("Persisted sandbox repair publish fingerprint has no output snapshot.")
        output_files = None
    else:
        if not isinstance(output_fingerprint, str) or not re.fullmatch(
            r"sha256:[0-9a-f]{64}", output_fingerprint
        ):
            raise ValueError("Persisted sandbox repair output has no valid publish fingerprint.")
        output_files = deserialize_sandbox_repair_files(output_files_json)
        expected_output_fingerprint, output_files = sandbox_repair_publish_fingerprint(
            repository=repository,
            branch=branch,
            root_dir=root_dir,
            attempt=attempt,
            source_commit_sha=fields["source_commit_sha"],
            files=output_files,
        )
        if expected_output_fingerprint != output_fingerprint:
            raise ValueError("Persisted sandbox repair output does not match its publish fingerprint.")
    if fields["commit_sha"] is not None and output_files is None:
        raise ValueError("Published sandbox repair has no exact durable output snapshot.")
    # Restore the exact sandbox diagnostic identity alongside the source
    # snapshot. Older repair snapshots may predate these fields; preserve
    # compatibility only when every diagnostic field is absent.
    diagnostic_fields = {
        "artifact_id": getattr(order, "sandbox_diagnostic_artifact_id", None),
        "source_commit_sha": getattr(order, "sandbox_diagnostic_source_commit_sha", None),
        "workflow_run_id": getattr(order, "sandbox_diagnostic_workflow_run_id", None),
        "run_attempt": getattr(order, "sandbox_diagnostic_run_attempt", None),
        "exit_code": getattr(order, "sandbox_diagnostic_exit_code", None),
        "diagnostic_tail": getattr(order, "sandbox_diagnostic_tail", None),
        "truncated": getattr(order, "sandbox_diagnostic_truncated", False),
    }
    diagnostic_present = any(
        diagnostic_fields[name] is not None
        for name in (
            "artifact_id",
            "source_commit_sha",
            "workflow_run_id",
            "run_attempt",
            "exit_code",
            "diagnostic_tail",
        )
    ) or diagnostic_fields["truncated"] is not False
    diagnostic = None
    persisted_diagnostic_fingerprint = getattr(order, "sandbox_repair_diagnostic_fingerprint", None)
    if diagnostic_present:
        if (
            diagnostic_fields["source_commit_sha"] != fields["source_commit_sha"]
            or isinstance(diagnostic_fields["artifact_id"], bool)
            or not isinstance(diagnostic_fields["artifact_id"], int)
            or diagnostic_fields["artifact_id"] <= 0
            or isinstance(diagnostic_fields["workflow_run_id"], bool)
            or not isinstance(diagnostic_fields["workflow_run_id"], int)
            or diagnostic_fields["workflow_run_id"] <= 0
            or isinstance(diagnostic_fields["run_attempt"], bool)
            or not isinstance(diagnostic_fields["run_attempt"], int)
            or diagnostic_fields["run_attempt"] <= 0
            or isinstance(diagnostic_fields["exit_code"], bool)
            or not isinstance(diagnostic_fields["exit_code"], int)
            or diagnostic_fields["exit_code"] == 0
            or diagnostic_fields["truncated"] is not False
            or not isinstance(diagnostic_fields["diagnostic_tail"], str)
            or not diagnostic_fields["diagnostic_tail"].strip()
            or len(diagnostic_fields["diagnostic_tail"]) > 8_000
            or any(
                ord(char) < 32 and char not in "\n\r\t"
                for char in diagnostic_fields["diagnostic_tail"]
            )
        ):
            raise ValueError("Persisted sandbox repair diagnostics are incomplete or mismatched.")
        diagnostic = {
            **diagnostic_fields,
            "diagnostic_tail": sanitize_sandbox_diagnostic_tail(
                diagnostic_fields["diagnostic_tail"]
            ),
        }
        if (
            not isinstance(persisted_diagnostic_fingerprint, str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", persisted_diagnostic_fingerprint)
        ):
            raise ValueError("Persisted sandbox repair diagnostic fingerprint is missing or invalid.")
        if sandbox_repair_diagnostic_fingerprint(diagnostic) != persisted_diagnostic_fingerprint:
            raise ValueError("Persisted sandbox repair diagnostic fingerprint does not match its evidence.")
    elif persisted_diagnostic_fingerprint is not None:
        raise ValueError("Persisted sandbox repair diagnostic fingerprint has no diagnostic evidence.")
    return {
        **restored,
        "commit_sha": fields["commit_sha"],
        "output_files": output_files,
        "publish_fingerprint": output_fingerprint,
        "diagnostic": diagnostic,
        "phase": "published" if fields["commit_sha"] is not None else "prepared",
    }

def restore_sandbox_repair_payload(
    *,
    repository: str,
    branch: str,
    root_dir: str,
    attempt: int,
    source_commit_sha: str,
    snapshot: str,
    expected_operation_key: str,
    expected_fingerprint: str,
) -> dict[str, object]:
    """Restore a persisted repair attempt only when every immutable identity matches.

    This is the restart boundary: a caller must not regenerate code or submit a
    provider operation until this function has validated the durable snapshot.
    """
    operation_key = sandbox_repair_operation_key(root_dir, branch, attempt)
    if operation_key != expected_operation_key:
        raise ValueError("Persisted sandbox repair operation key does not match its identity.")
    files = deserialize_sandbox_repair_files(snapshot)
    fingerprint, normalized = sandbox_repair_fingerprint(
        repository=repository,
        branch=branch,
        root_dir=root_dir,
        attempt=attempt,
        source_commit_sha=source_commit_sha,
        files=files,
    )
    if fingerprint != expected_fingerprint:
        raise ValueError("Persisted sandbox repair fingerprint does not match its files or source.")
    return {
        "operation_key": operation_key,
        "request_fingerprint": fingerprint,
        "source_commit_sha": source_commit_sha,
        "attempt": attempt,
        "files": normalized,
    }
