"""Pure, fail-closed broker job contract and lifecycle state machine.

This module is deliberately storage- and transport-agnostic. It does not
authenticate HTTP requests, persist nonces, launch VMs, or claim isolation.
Those responsibilities belong to a separately deployed broker adapter.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping


MAX_REQUEST_BYTES = 16 * 1024
MAX_BUNDLE_BYTES = 20 * 1024 * 1024
MAX_REQUEST_TTL = timedelta(minutes=2)
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
HEX_256 = re.compile(r"^[0-9a-f]{64}$")
UTC_TIMESTAMP = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$"
)
RESOURCE_PROFILES = {"discord-small-v1"}
DSL_VERSIONS = {"1"}
REQUEST_FIELDS = {
    "schema_version", "job_id", "tenant_id", "idempotency_key",
    "request_nonce", "issued_at", "expires_at", "project_digest",
    "criteria_digest", "harness_version", "harness_digest",
    "dsl_version", "resource_profile_version", "bundle_size_bytes",
}
TERMINAL_STATES = {
    "PASS", "FAIL", "CANNOT_VERIFY", "INFRA_ERROR", "TIMEOUT", "CANCELLED",
}
ALLOWED_TRANSITIONS = {
    "QUEUED": {"VALIDATING", "CANCELLED", "INFRA_ERROR", "CLEANUP_PENDING"},
    "VALIDATING": {"STARTING", "CANNOT_VERIFY", "FAIL", "INFRA_ERROR", "CANCELLED", "CLEANUP_PENDING"},
    "STARTING": {"RUNNING", "INFRA_ERROR", "TIMEOUT", "CANCELLED", "CLEANUP_PENDING"},
    "RUNNING": {"COLLECTING", "FAIL", "INFRA_ERROR", "TIMEOUT", "CANCELLED", "CLEANUP_PENDING"},
    "COLLECTING": {"PASS", "FAIL", "CANNOT_VERIFY", "INFRA_ERROR", "TIMEOUT", "CLEANUP_PENDING"},
    "CLEANUP_PENDING": {"PASS", "FAIL", "CANNOT_VERIFY", "INFRA_ERROR", "TIMEOUT", "CANCELLED"},
}


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise SandboxJobError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


class SandboxJobError(ValueError):
    """Raised when a broker job request or state transition is unsafe."""


def _text(value: Any, field: str) -> str:
    if type(value) is not str or not SAFE_ID.fullmatch(value):
        raise SandboxJobError(f"{field} must be a bounded safe identifier")
    return value


def _digest(value: Any, field: str) -> str:
    if type(value) is not str or not HEX_256.fullmatch(value):
        raise SandboxJobError(f"{field} must be a lowercase SHA-256 digest")
    return value


def _timestamp(value: Any, field: str) -> datetime:
    if type(value) is not str or not UTC_TIMESTAMP.fullmatch(value):
        raise SandboxJobError(f"{field} must be a UTC RFC3339 timestamp")
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise SandboxJobError(f"{field} is not a valid timestamp") from exc


MAX_CANONICAL_JSON_DEPTH = 16
MAX_CANONICAL_JSON_NODES = 4096


def _check_canonical_value(value: Any, *, depth: int = 0, budget: list[int]) -> None:
    budget[0] -= 1
    if budget[0] < 0:
        raise SandboxJobError("request JSON contains too many values")
    if depth > MAX_CANONICAL_JSON_DEPTH:
        raise SandboxJobError("request JSON nesting is too deep")
    if type(value) is dict:
        for key, item in value.items():
            if type(key) is not str:
                raise SandboxJobError("request JSON object keys must be strings")
            _check_canonical_value(item, depth=depth + 1, budget=budget)
    elif type(value) is list:
        for item in value:
            _check_canonical_value(item, depth=depth + 1, budget=budget)
    elif value is None or type(value) in (str, bool, int, float):
        return
    else:
        raise SandboxJobError("request contains a non-JSON value")


def _canonical_json(value: Mapping[str, Any]) -> bytes:
    try:
        normalized = dict(value)
        _check_canonical_value(normalized, budget=[MAX_CANONICAL_JSON_NODES])
        return json.dumps(
            normalized, sort_keys=True, separators=(",", ":"),
            ensure_ascii=False, allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError, RecursionError, OverflowError) as exc:
        raise SandboxJobError("request cannot be canonicalized") from exc


def validate_job_request(
    raw_request: str | bytes,
    *,
    now: datetime | None = None,
    max_bundle_bytes: int = MAX_BUNDLE_BYTES,
) -> dict[str, Any]:
    """Validate a broker job envelope; caller must authenticate it separately.

    Returns a normalized copy plus a deterministic request fingerprint.
    No nonce is consumed and no persistent replay protection is implied.
    """
    if type(max_bundle_bytes) is not int or not 0 < max_bundle_bytes <= MAX_BUNDLE_BYTES:
        raise SandboxJobError("invalid broker bundle-size policy")
    if type(raw_request) not in (str, bytes):
        raise SandboxJobError("request must be UTF-8 text or bytes")
    try:
        raw = raw_request.encode("utf-8") if type(raw_request) is str else raw_request
    except UnicodeEncodeError as exc:
        raise SandboxJobError("request is not valid UTF-8") from exc
    if not raw or len(raw) > MAX_REQUEST_BYTES:
        raise SandboxJobError("request is empty or exceeds size limit")
    try:
        request = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise SandboxJobError("request is not valid JSON") from exc
    if type(request) is not dict or set(request) != REQUEST_FIELDS:
        raise SandboxJobError("request fields do not match the protocol schema")
    if type(request["schema_version"]) is not int or request["schema_version"] != 1:
        raise SandboxJobError("unsupported broker request schema version")

    for field in ("job_id", "tenant_id", "idempotency_key", "request_nonce", "harness_version"):
        _text(request[field], field)
    for field in ("project_digest", "criteria_digest", "harness_digest"):
        _digest(request[field], field)
    if type(request["resource_profile_version"]) is not str or request["resource_profile_version"] not in RESOURCE_PROFILES:
        raise SandboxJobError("unsupported resource profile")
    if type(request["dsl_version"]) is not str or request["dsl_version"] not in DSL_VERSIONS:
        raise SandboxJobError("unsupported declarative test DSL version")
    size = request["bundle_size_bytes"]
    if type(size) is not int or size <= 0 or size > max_bundle_bytes:
        raise SandboxJobError("bundle size is outside the permitted limit")

    issued = _timestamp(request["issued_at"], "issued_at")
    expires = _timestamp(request["expires_at"], "expires_at")
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() != timedelta(0):
        raise SandboxJobError("now must be timezone-aware UTC")
    if expires <= issued or expires - issued > MAX_REQUEST_TTL:
        raise SandboxJobError("request validity window is invalid")
    if issued > current + timedelta(seconds=30) or expires <= current:
        raise SandboxJobError("request is not currently valid")

    normalized = dict(request)
    normalized["request_fingerprint"] = hashlib.sha256(_canonical_json(request)).hexdigest()
    return normalized


def create_job_record(validated_request: Mapping[str, Any]) -> dict[str, Any]:
    """Create the immutable initial record from a previously validated request."""
    required = REQUEST_FIELDS | {"request_fingerprint"}
    if type(validated_request) is not dict or set(validated_request) != required:
        raise SandboxJobError("validated request shape is invalid")
    fingerprint = validated_request["request_fingerprint"]
    if type(fingerprint) is not str or not HEX_256.fullmatch(fingerprint):
        raise SandboxJobError("request fingerprint is invalid")
    immutable = {
        key: validated_request[key]
        for key in sorted(REQUEST_FIELDS)
    }
    if hashlib.sha256(_canonical_json(immutable)).hexdigest() != fingerprint:
        raise SandboxJobError("validated request fingerprint does not match its fields")
    return {
        **immutable,
        "request_fingerprint": fingerprint,
        "state": "QUEUED",
        "revision": 0,
    }


def transition_job(
    current: Mapping[str, Any],
    next_state: str,
    *,
    expected_revision: int,
    verified_report: bool = False,
    vm_cleanup_confirmed: bool = False,
) -> dict[str, Any]:
    """Return a new job state; caller must persist with compare-and-swap.

    The record is never mutated. A PASS requires independently verified
    signed report evidence and a cleanup attestation. In the current adapter,
    cleanup is only worker-attested; provider-side verification is not yet
    implemented and must gate production quota release. Terminal states are final.
    """
    if type(current) is not dict:
        raise SandboxJobError("job record must be an object")
    if type(expected_revision) is not int or expected_revision < 0:
        raise SandboxJobError("expected_revision must be a non-negative integer")
    record_fields = REQUEST_FIELDS | {"request_fingerprint", "state", "revision"}
    if set(current) != record_fields:
        raise SandboxJobError("job record fields do not match the protocol schema")
    if type(current.get("revision")) is not int or current["revision"] < 0:
        raise SandboxJobError("job record revision is invalid")
    if current["revision"] != expected_revision:
        raise SandboxJobError("stale job revision")
    fingerprint = current.get("request_fingerprint")
    if type(fingerprint) is not str or not HEX_256.fullmatch(fingerprint):
        raise SandboxJobError("job record fingerprint is invalid")
    immutable = {key: current[key] for key in sorted(REQUEST_FIELDS)}
    if hashlib.sha256(_canonical_json(immutable)).hexdigest() != fingerprint:
        raise SandboxJobError("job record fingerprint does not match its fields")
    state = current.get("state")
    if type(state) is not str:
        raise SandboxJobError("job record state is invalid")
    if type(next_state) is not str:
        raise SandboxJobError("next job state is invalid")
    if state in TERMINAL_STATES:
        raise SandboxJobError("terminal job state is immutable")
    if state not in ALLOWED_TRANSITIONS or next_state not in ALLOWED_TRANSITIONS[state]:
        raise SandboxJobError("job state transition is not allowed")
    if type(verified_report) is not bool or type(vm_cleanup_confirmed) is not bool:
        raise SandboxJobError("transition evidence flags must be booleans")
    if next_state == "PASS":
        if not (verified_report and vm_cleanup_confirmed):
            raise SandboxJobError("PASS requires verified report and confirmed VM cleanup")
    elif next_state in TERMINAL_STATES:
        if verified_report:
            raise SandboxJobError("verified PASS report evidence is only valid for PASS")
        # Every terminal outcome releases the worker lease and active-job quota.
        # Do not permit that while an isolated VM may still exist. The only
        # exception is an unclaimed QUEUED job, for which no VM could have started.
        if not (next_state == "CANCELLED" and state == "QUEUED") and not vm_cleanup_confirmed:
            raise SandboxJobError(
                "terminal job outcome requires confirmed VM cleanup"
            )
    elif verified_report or vm_cleanup_confirmed:
        raise SandboxJobError("terminal evidence cannot be attached to a non-terminal transition")

    updated = dict(current)
    updated["state"] = next_state
    updated["revision"] = expected_revision + 1
    return updated
