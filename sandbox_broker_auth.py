"""Fail-closed primitives for authenticating private sandbox-broker API requests.

This module is not an HTTP server or a production credential store. The caller
must provide a server-side credential lookup and an atomic, durable nonce
consumer (for example, a unique constraint in the dedicated broker database).
"""
from __future__ import annotations

import hashlib
import hmac
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

_KEY_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$")
_NONCE = re.compile(r"^[A-Za-z0-9_-]{22,128}$")
_TIMESTAMP = re.compile(r"^[0-9]{10}$")
_SIGNATURE = re.compile(r"^v1=([0-9a-f]{64})$")
_METHOD = re.compile(r"^[A-Z]{3,10}$")
_MAX_BODY_BYTES = 64 * 1024
_MAX_CLOCK_SKEW_SECONDS = 300
_NONCE_TTL_SECONDS = 600


class BrokerAuthenticationUnavailable(RuntimeError):
    """A trusted credential or replay store failed; callers must fail closed."""


@dataclass(frozen=True, slots=True)
class BrokerPrincipal:
    """Identity resolved exclusively from a trusted server-side credential."""

    key_id: str
    tenant_id: str


@dataclass(frozen=True, slots=True)
class BrokerAuthHeaders:
    key_id: str
    timestamp: str
    nonce: str
    signature: str


CredentialLookup = Callable[[str], Awaitable[tuple[bytes, str, int] | None]]
NonceConsumer = Callable[[str, str, int, int], Awaitable[bool]]


def canonical_request(
    method: str,
    path: str,
    timestamp: str,
    nonce: str,
    body: bytes,
) -> bytes:
    """Build the exact byte sequence signed by broker clients."""
    if not isinstance(method, str) or not _METHOD.fullmatch(method):
        raise ValueError("Broker HTTP method is invalid.")
    if (
        not isinstance(path, str)
        or not path.startswith("/")
        or path.startswith("//")
        or any(ord(char) < 0x21 or ord(char) > 0x7E for char in path)
        or "\n" in path
        or "\r" in path
    ):
        raise ValueError("Broker request path is invalid.")
    if not isinstance(timestamp, str) or not _TIMESTAMP.fullmatch(timestamp):
        raise ValueError("Broker timestamp is invalid.")
    if not isinstance(nonce, str) or not _NONCE.fullmatch(nonce):
        raise ValueError("Broker nonce is invalid.")
    if not isinstance(body, bytes) or len(body) > _MAX_BODY_BYTES:
        raise ValueError("Broker request body is invalid or too large.")
    digest = hashlib.sha256(body).hexdigest()
    return "\n".join((method, path, timestamp, nonce, digest)).encode("ascii")


def sign_request(
    secret: bytes,
    method: str,
    path: str,
    timestamp: str,
    nonce: str,
    body: bytes,
) -> str:
    """Create a v1 signature; intended for clients and deterministic tests."""
    if not isinstance(secret, bytes) or len(secret) < 32:
        raise ValueError("Broker signing key must contain at least 32 bytes.")
    message = canonical_request(method, path, timestamp, nonce, body)
    return "v1=" + hmac.new(secret, message, hashlib.sha256).hexdigest()


async def authenticate_broker_request(
    headers: BrokerAuthHeaders,
    *,
    method: str,
    path: str,
    body: bytes,
    credential_lookup: CredentialLookup,
    consume_nonce: NonceConsumer,
    now: int | None = None,
) -> BrokerPrincipal:
    """Authenticate signature, freshness, and replay atomically; never trust body tenant IDs.

    consume_nonce(key_id, nonce, credential_version, expires_at) must be a durable atomic insert
    that returns False when that key/nonce pair was already consumed.
    """
    if not isinstance(headers, BrokerAuthHeaders):
        raise ValueError("Broker authentication headers are invalid.")
    if not isinstance(headers.key_id, str) or not _KEY_ID.fullmatch(headers.key_id):
        raise ValueError("Broker credential identifier is invalid.")
    if not isinstance(headers.timestamp, str) or not _TIMESTAMP.fullmatch(headers.timestamp):
        raise ValueError("Broker timestamp is invalid.")
    if not isinstance(headers.nonce, str) or not _NONCE.fullmatch(headers.nonce):
        raise ValueError("Broker nonce is invalid.")
    signature_match = (
        _SIGNATURE.fullmatch(headers.signature)
        if isinstance(headers.signature, str)
        else None
    )
    if signature_match is None:
        raise ValueError("Broker signature is invalid.")

    current_time = int(time.time()) if now is None else now
    if type(current_time) is not int:
        raise ValueError("Broker clock value is invalid.")
    request_time = int(headers.timestamp)
    if abs(current_time - request_time) > _MAX_CLOCK_SKEW_SECONDS:
        raise ValueError("Broker request timestamp is outside the allowed window.")

    message = canonical_request(
        method, path, headers.timestamp, headers.nonce, body
    )
    try:
        credential = await credential_lookup(headers.key_id)
    except Exception as exc:
        # Do not leak database/KMS exception details to an HTTP caller.
        raise BrokerAuthenticationUnavailable(
            "Broker authentication dependency is unavailable."
        ) from None
    if credential is None:
        raise ValueError("Broker credentials are invalid.")
    if (
        not isinstance(credential, tuple)
        or len(credential) != 3
    ):
        raise ValueError("Broker credential record is invalid.")
    secret, tenant_id, credential_version = credential
    if (
        not isinstance(secret, bytes)
        or len(secret) < 32
        or not isinstance(tenant_id, str)
        or not _KEY_ID.fullmatch(tenant_id)
        or type(credential_version) is not int
        or credential_version < 1
    ):
        raise ValueError("Broker credential record is invalid.")

    expected = hmac.new(secret, message, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature_match.group(1), expected):
        raise ValueError("Broker signature verification failed.")

    try:
        accepted = await consume_nonce(
            headers.key_id, headers.nonce, credential_version,
            request_time + _NONCE_TTL_SECONDS
        )
    except Exception:
        # A replay-store outage is never permission to accept the request.
        raise BrokerAuthenticationUnavailable(
            "Broker authentication dependency is unavailable."
        ) from None
    if accepted is not True:
        raise ValueError("Broker request nonce was already used or could not be stored.")

    return BrokerPrincipal(key_id=headers.key_id, tenant_id=tenant_id)
