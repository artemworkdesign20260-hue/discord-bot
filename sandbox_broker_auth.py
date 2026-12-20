"""Ed25519 authentication for broker job request envelopes.

This verifies who signed a bounded request. It does not prevent replay: the
broker must atomically consume the request nonce/idempotency key in durable
storage before accepting or enqueueing the job.
"""
from __future__ import annotations

import base64
import binascii
import json
from typing import Any, Mapping
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from sandbox_broker_protocol import (
    MAX_REQUEST_BYTES,
    SandboxJobError,
    SAFE_ID,
    _canonical_json,
    validate_job_request,
)


MAX_SIGNED_ENVELOPE_BYTES = MAX_REQUEST_BYTES + 512
ENVELOPE_FIELDS = {"request", "key_id", "signature_algorithm", "signature"}
SIGNATURE_CONTEXT = b"grox-sandbox-job-request-v1\x00"


def _signature_message(key_id: str, canonical_request: bytes) -> bytes:
    """Domain-separate signatures and bind them to the selected key identity."""
    return SIGNATURE_CONTEXT + key_id.encode("ascii") + b"\x00" + canonical_request


class SandboxRequestAuthError(ValueError):
    """Raised when a broker request envelope cannot be authenticated."""


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise SandboxRequestAuthError("signed request contains duplicate JSON keys")
        result[key] = value
    return result


def verify_signed_job_request(
    raw_envelope: str | bytes,
    *,
    trusted_keys: Mapping[str, bytes],
    trusted_key_tenants: Mapping[str, str],
    expected_tenant_id: str,
    now=None,
    max_bundle_bytes: int = 20 * 1024 * 1024,
) -> dict[str, Any]:
    """Authenticate and validate a signed job request.

    The signature covers a protocol-specific context, the selected key ID,
    and canonical JSON for the nested request before its derived fingerprint
    is added. Callers must still enforce durable nonce/idempotency replay
    protection atomically. The caller must derive expected_tenant_id from
    its authenticated principal, never from an untrusted request field.
    """
    if type(raw_envelope) not in (str, bytes):
        raise SandboxRequestAuthError("signed envelope must be UTF-8 text or bytes")
    try:
        encoded = raw_envelope.encode("utf-8") if type(raw_envelope) is str else raw_envelope
    except UnicodeEncodeError as exc:
        raise SandboxRequestAuthError("signed envelope is not valid UTF-8") from exc
    if not encoded or len(encoded) > MAX_SIGNED_ENVELOPE_BYTES:
        raise SandboxRequestAuthError("signed envelope is empty or exceeds size limit")
    try:
        envelope = json.loads(
            encoded.decode("utf-8"),
            object_pairs_hook=_unique_pairs,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise SandboxRequestAuthError("signed envelope is not valid JSON") from exc
    if type(envelope) is not dict or set(envelope) != ENVELOPE_FIELDS:
        raise SandboxRequestAuthError("signed envelope fields do not match the protocol")

    key_id = envelope["key_id"]
    if type(key_id) is not str or not SAFE_ID.fullmatch(key_id):
        raise SandboxRequestAuthError("signing key ID is invalid")
    if envelope["signature_algorithm"] != "Ed25519":
        raise SandboxRequestAuthError("unsupported request signature algorithm")
    public_key = trusted_keys.get(key_id)
    if type(public_key) is not bytes or len(public_key) != 32:
        raise SandboxRequestAuthError("unknown or invalid request signing key")
    encoded_signature = envelope["signature"]
    if type(encoded_signature) is not str or len(encoded_signature) > 128:
        raise SandboxRequestAuthError("request signature encoding is invalid")
    try:
        signature = base64.b64decode(encoded_signature, validate=True)
        if len(signature) != 64:
            raise SandboxRequestAuthError("request signature length is invalid")
        request_payload = envelope["request"]
        if type(request_payload) is not dict:
            raise SandboxRequestAuthError("signed request payload must be an object")
        canonical = _canonical_json(request_payload)
        Ed25519PublicKey.from_public_bytes(public_key).verify(
            signature, _signature_message(key_id, canonical)
        )
    except (ValueError, TypeError, binascii.Error, InvalidSignature, SandboxJobError) as exc:
        raise SandboxRequestAuthError("request signature verification failed") from exc

    if type(expected_tenant_id) is not str or not SAFE_ID.fullmatch(expected_tenant_id):
        raise SandboxRequestAuthError("authenticated tenant identity is invalid")
    if not isinstance(trusted_key_tenants, Mapping):
        raise SandboxRequestAuthError("trusted signing-key tenant registry is invalid")
    key_tenant_id = trusted_key_tenants.get(key_id)
    if type(key_tenant_id) is not str or not SAFE_ID.fullmatch(key_tenant_id):
        raise SandboxRequestAuthError("signing key is not bound to a tenant")
    if key_tenant_id != expected_tenant_id:
        raise SandboxRequestAuthError("signing key does not belong to authenticated tenant")
    if request_payload.get("tenant_id") != expected_tenant_id:
        raise SandboxRequestAuthError("signed request tenant does not match authenticated tenant")

    try:
        return validate_job_request(
            canonical,
            now=now,
            max_bundle_bytes=max_bundle_bytes,
        )
    except SandboxJobError as exc:
        raise SandboxRequestAuthError("authenticated request violates broker policy") from exc
