"""Fail-closed verification for signed reports from the future sandbox broker.

This module validates broker evidence only. It does not execute generated code,
contact a broker, or make sandbox infrastructure claims.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


MAX_REPORT_BYTES = 64 * 1024
MAX_SUMMARY_CHARS = 500
MAX_SAFE_INTEGER = (2**53) - 1
MAX_REPORT_TTL = timedelta(minutes=5)
CLOCK_SKEW = timedelta(seconds=30)

# Hard upper bounds prevent a misconfigured caller from silently disabling
# the broker report's resource ceilings.
POLICY_LIMIT_CEILINGS = {
    "max_cpu_seconds": 3600,
    "max_wall_seconds": 3600,
    "max_processes": 1024,
    "max_memory_bytes": 8 * 1024 * 1024 * 1024,
    "max_disk_bytes": 8 * 1024 * 1024 * 1024,
    "max_output_bytes": 16 * 1024 * 1024,
}

TOP_LEVEL_FIELDS = {
    "schema_version", "report_id", "job_id", "project_digest",
    "criteria_digest", "harness_version", "harness_digest", "broker_version",
    "resource_profile_version", "status", "criteria", "resource_usage",
    "started_at", "finished_at", "issued_at", "expires_at", "key_id",
    "signature_algorithm", "broker_signature",
}
CRITERION_FIELDS = {"criterion_id", "status", "assertions"}
ASSERTION_FIELDS = {"assertion_id", "status", "summary"}
RESOURCE_FIELDS = {
    "cpu_seconds", "process_count", "peak_memory_bytes", "disk_bytes",
    "stdout_stderr_bytes", "cleanup_confirmed", "vm_destroyed", "exit_code",
}
STATUSES = {"PASS", "FAIL", "CANNOT_VERIFY", "INFRA_ERROR", "TIMEOUT"}
CRITERION_STATUSES = {"PASS", "FAIL", "CANNOT_VERIFY", "MANUAL_REQUIRED"}
ASSERTION_STATUSES = {"PASS", "FAIL"}
HEX_256 = re.compile(r"^[0-9a-f]{64}$")
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
UTC_TIMESTAMP = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$"
)


class SandboxReportError(ValueError):
    """Raised when a broker report cannot be trusted."""


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise SandboxReportError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_non_json_constant(value: str) -> None:
    raise SandboxReportError(f"invalid JSON constant: {value}")


def _validate_json_value(value: Any, depth: int = 0) -> None:
    if depth > 12:
        raise SandboxReportError("report nesting is too deep")
    if value is None or type(value) in (str, bool):
        return
    if type(value) is int:
        if abs(value) > MAX_SAFE_INTEGER:
            raise SandboxReportError("integer exceeds interoperable JSON range")
        return
    if type(value) is list:
        if len(value) > 256:
            raise SandboxReportError("array is too large")
        for item in value:
            _validate_json_value(item, depth + 1)
        return
    if type(value) is dict:
        if len(value) > 64:
            raise SandboxReportError("object has too many fields")
        for key, item in value.items():
            if type(key) is not str:
                raise SandboxReportError("object keys must be strings")
            _validate_json_value(item, depth + 1)
        return
    raise SandboxReportError("unsupported JSON value type")


def _canonical_payload(report: Mapping[str, Any]) -> bytes:
    payload = {key: value for key, value in report.items() if key != "broker_signature"}
    _validate_json_value(payload)
    try:
        return json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise SandboxReportError("report cannot be canonicalized") from exc


def _timestamp(value: Any, field: str) -> datetime:
    if type(value) is not str or not UTC_TIMESTAMP.fullmatch(value):
        raise SandboxReportError(f"{field} must be a UTC RFC3339 timestamp")
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise SandboxReportError(f"{field} is not a valid timestamp") from exc


def _require_text(value: Any, field: str, max_length: int = 128) -> str:
    if type(value) is not str or not value or len(value) > max_length:
        raise SandboxReportError(f"{field} must be a non-empty bounded string")
    if value != value.strip() or any(ord(char) < 32 for char in value):
        raise SandboxReportError(f"{field} contains invalid whitespace/control characters")
    return value


def _verify_signature(
    report: Mapping[str, Any], trusted_keys: Mapping[str, bytes]
) -> None:
    key_id = _require_text(report.get("key_id"), "key_id")
    if report.get("signature_algorithm") != "Ed25519":
        raise SandboxReportError("unsupported signature algorithm")
    public_key = trusted_keys.get(key_id)
    if type(public_key) is not bytes or len(public_key) != 32:
        raise SandboxReportError("unknown or invalid broker signing key")
    encoded = report.get("broker_signature")
    if type(encoded) is not str or len(encoded) > 128:
        raise SandboxReportError("invalid broker signature encoding")
    try:
        signature = base64.b64decode(encoded, validate=True)
        if len(signature) != 64:
            raise SandboxReportError("invalid Ed25519 signature length")
        Ed25519PublicKey.from_public_bytes(public_key).verify(
            signature, _canonical_payload(report)
        )
    except (ValueError, binascii.Error, InvalidSignature) as exc:
        raise SandboxReportError("broker signature verification failed") from exc


def _validate_policy_limits(
    *,
    max_cpu_seconds: int,
    max_wall_seconds: int,
    max_processes: int,
    max_memory_bytes: int,
    max_disk_bytes: int,
    max_output_bytes: int,
) -> None:
    """Reject invalid or dangerously permissive verifier configuration."""
    values = {
        "max_cpu_seconds": max_cpu_seconds,
        "max_wall_seconds": max_wall_seconds,
        "max_processes": max_processes,
        "max_memory_bytes": max_memory_bytes,
        "max_disk_bytes": max_disk_bytes,
        "max_output_bytes": max_output_bytes,
    }
    for name, value in values.items():
        ceiling = POLICY_LIMIT_CEILINGS[name]
        if type(value) is not int or value <= 0 or value > ceiling:
            raise SandboxReportError(
                f"invalid verifier policy limit: {name}"
            )


def verify_sandbox_report(
    raw_report: str | bytes,
    *,
    trusted_keys: Mapping[str, bytes],
    expected_job_id: str,
    expected_project_digest: str,
    expected_criteria_digest: str,
    expected_harness_version: str,
    expected_harness_digest: str,
    expected_resource_profile_version: str,
    expected_criterion_ids: Sequence[str],
    now: datetime | None = None,
    max_cpu_seconds: int = 60,
    max_wall_seconds: int = 60,
    max_processes: int = 64,
    max_memory_bytes: int = 512 * 1024 * 1024,
    max_disk_bytes: int = 128 * 1024 * 1024,
    max_output_bytes: int = 256 * 1024,
) -> dict[str, Any]:
    """Validate a broker report and return a small trusted status summary.

    PASS is returned only after signature, identity, freshness, complete
    criterion coverage, resource ceilings, successful exit, and VM cleanup
    have all been verified. All unexpected or incomplete evidence raises.
    """
    _validate_policy_limits(
        max_cpu_seconds=max_cpu_seconds,
        max_wall_seconds=max_wall_seconds,
        max_processes=max_processes,
        max_memory_bytes=max_memory_bytes,
        max_disk_bytes=max_disk_bytes,
        max_output_bytes=max_output_bytes,
    )
    if type(raw_report) not in (str, bytes):
        raise SandboxReportError("report must be UTF-8 text or bytes")
    try:
        encoded = raw_report.encode("utf-8") if type(raw_report) is str else raw_report
    except UnicodeEncodeError as exc:
        raise SandboxReportError("report is not valid UTF-8") from exc
    if not encoded or len(encoded) > MAX_REPORT_BYTES:
        raise SandboxReportError("report is empty or exceeds size limit")
    try:
        report = json.loads(
            encoded.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_non_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise SandboxReportError("report is not valid JSON") from exc
    if type(report) is not dict or set(report) != TOP_LEVEL_FIELDS:
        raise SandboxReportError("report fields do not match the protocol schema")
    _validate_json_value(report)

    if type(report["schema_version"]) is not int or report["schema_version"] != 1:
        raise SandboxReportError("unsupported report schema version")
    report_id = _require_text(report["report_id"], "report_id")
    job_id = _require_text(report["job_id"], "job_id")
    if not SAFE_ID.fullmatch(report_id) or job_id != expected_job_id:
        raise SandboxReportError("report or job identity mismatch")
    if not isinstance(expected_project_digest, str) or not HEX_256.fullmatch(expected_project_digest):
        raise SandboxReportError("expected project digest is invalid")
    if not isinstance(expected_criteria_digest, str) or not HEX_256.fullmatch(expected_criteria_digest):
        raise SandboxReportError("expected criteria digest is invalid")
    if not isinstance(expected_job_id, str) or not expected_job_id:
        raise SandboxReportError("expected job ID is invalid")
    if type(report["project_digest"]) is not str or not HEX_256.fullmatch(report["project_digest"]):
        raise SandboxReportError("project digest is malformed")
    if type(report["criteria_digest"]) is not str or not HEX_256.fullmatch(report["criteria_digest"]):
        raise SandboxReportError("criteria digest is malformed")
    if report["project_digest"] != expected_project_digest:
        raise SandboxReportError("project digest mismatch")
    if report["criteria_digest"] != expected_criteria_digest:
        raise SandboxReportError("criteria digest mismatch")
    if (
        type(expected_harness_digest) is not str
        or not HEX_256.fullmatch(expected_harness_digest)
        or type(report["harness_digest"]) is not str
        or not HEX_256.fullmatch(report["harness_digest"])
        or report["harness_digest"] != expected_harness_digest
    ):
        raise SandboxReportError("harness digest mismatch or malformed digest")
    if report["harness_version"] != expected_harness_version:
        raise SandboxReportError("harness version mismatch")
    if report["resource_profile_version"] != expected_resource_profile_version:
        raise SandboxReportError("resource profile version mismatch")
    for field in ("harness_version", "broker_version", "resource_profile_version"):
        _require_text(report[field], field)
    if type(report["status"]) is not str or report["status"] not in STATUSES:
        raise SandboxReportError("unknown overall report status")

    started = _timestamp(report["started_at"], "started_at")
    finished = _timestamp(report["finished_at"], "finished_at")
    issued = _timestamp(report["issued_at"], "issued_at")
    expires = _timestamp(report["expires_at"], "expires_at")
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        raise SandboxReportError("verification clock must be timezone-aware")
    current = current.astimezone(timezone.utc)
    if not (started <= finished <= issued <= expires):
        raise SandboxReportError("report timestamps are out of order")
    if (finished - started).total_seconds() > max_wall_seconds:
        raise SandboxReportError("sandbox wall-clock deadline exceeded")
    if issued - started > MAX_REPORT_TTL or expires - issued > MAX_REPORT_TTL:
        raise SandboxReportError("report validity window exceeds limit")
    if issued > current + CLOCK_SKEW or expires <= current:
        raise SandboxReportError("report is not currently valid")

    ids = list(expected_criterion_ids)
    if any(type(item) is not str for item in ids):
        raise SandboxReportError("expected criterion IDs must be strings")
    if not ids or len(ids) > 10 or len(ids) != len(set(ids)):
        raise SandboxReportError("expected criterion IDs are invalid")
    if any(type(item) is not str or not re.fullmatch(r"AC-(0[1-9]|10)", item) for item in ids):
        raise SandboxReportError("expected criterion IDs are not canonical")
    criteria = report["criteria"]
    if type(criteria) is not list or len(criteria) != len(ids):
        raise SandboxReportError("criterion coverage is incomplete")
    actual_ids = []
    for item in criteria:
        if type(item) is not dict or set(item) != CRITERION_FIELDS:
            raise SandboxReportError("criterion entry has an invalid shape")
        criterion_id = item["criterion_id"]
        if type(criterion_id) is not str:
            raise SandboxReportError("criterion ID must be a string")
        actual_ids.append(criterion_id)
        if type(item["status"]) is not str or item["status"] not in CRITERION_STATUSES:
            raise SandboxReportError("unknown criterion status")
        assertions = item["assertions"]
        if type(assertions) is not list or not assertions:
            raise SandboxReportError("criterion has no assertion evidence")
        assertion_ids = set()
        for assertion in assertions:
            if type(assertion) is not dict or set(assertion) != ASSERTION_FIELDS:
                raise SandboxReportError("assertion entry has an invalid shape")
            assertion_id = _require_text(assertion["assertion_id"], "assertion_id")
            if not SAFE_ID.fullmatch(assertion_id) or assertion_id in assertion_ids:
                raise SandboxReportError("assertion IDs are invalid or duplicated")
            assertion_ids.add(assertion_id)
            if type(assertion["status"]) is not str or assertion["status"] not in ASSERTION_STATUSES:
                raise SandboxReportError("unknown assertion status")
            _require_text(assertion["summary"], "assertion summary", MAX_SUMMARY_CHARS)
    if actual_ids != ids:
        raise SandboxReportError("criterion IDs are missing, duplicated, or reordered")

    usage = report["resource_usage"]
    if type(usage) is not dict or set(usage) != RESOURCE_FIELDS:
        raise SandboxReportError("resource usage summary has an invalid shape")
    for field, ceiling in (
        ("cpu_seconds", max_cpu_seconds),
        ("process_count", max_processes),
        ("peak_memory_bytes", max_memory_bytes),
        ("disk_bytes", max_disk_bytes),
        ("stdout_stderr_bytes", max_output_bytes),
    ):
        value = usage[field]
        if type(value) is not int or value < 0 or value > ceiling:
            raise SandboxReportError(f"resource limit invalid or exceeded: {field}")
    if type(usage["cleanup_confirmed"]) is not bool or type(usage["vm_destroyed"]) is not bool:
        raise SandboxReportError("cleanup fields must be booleans")
    if type(usage["exit_code"]) is not int:
        raise SandboxReportError("exit_code must be an integer")

    _verify_signature(report, trusted_keys)

    if report["status"] == "PASS":
        if any(item["status"] != "PASS" for item in criteria):
            raise SandboxReportError("PASS report contains a non-passing criterion")
        if any(
            assertion["status"] != "PASS"
            for item in criteria for assertion in item["assertions"]
        ):
            raise SandboxReportError("PASS report contains a failed assertion")
        if usage["exit_code"] != 0:
            raise SandboxReportError("PASS report has a non-zero guest exit code")
        if not usage["cleanup_confirmed"] or not usage["vm_destroyed"]:
            raise SandboxReportError("PASS report lacks confirmed VM cleanup")

    return {
        "status": report["status"],
        "report_id": report_id,
        "job_id": job_id,
        "criterion_count": len(criteria),
        "verified_signature": True,
        "vm_destroyed": usage["vm_destroyed"],
    }
