"""Private HTTP adapter for the dedicated sandbox broker.

This app factory is dependency-injected. It does not create a database pool,
decrypt KMS material, or start a listener; deployment must supply those trusted
dependencies and enforce TLS at the private ingress.
"""
from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping

from aiohttp import web

from sandbox_broker_auth import (
    BrokerAuthHeaders,
    BrokerAuthenticationUnavailable,
    authenticate_broker_request,
)
from sandbox_broker_protocol import QAJobSubmission

JOBS_PATH = "/v1/qa/jobs"
MAX_REQUEST_BYTES = 64 * 1024

CredentialLookup = Callable[[str], Awaitable[tuple[bytes, str] | None]]
NonceConsumer = Callable[[str, str, int], Awaitable[bool]]
EnqueueJob = Callable[[str, QAJobSubmission], Awaitable[Mapping]]


def create_broker_app(
    *,
    credential_lookup: CredentialLookup,
    consume_nonce: NonceConsumer,
    enqueue_job: EnqueueJob,
) -> web.Application:
    """Create the private broker API with trusted dependencies injected."""

    async def create_job(request: web.Request) -> web.Response:
        # Sign and verify exactly the raw request target. Reject query strings
        # rather than allowing proxies/routers to disagree about path binding.
        if request.raw_path != JOBS_PATH:
            return web.json_response({"error": "invalid_request_target"}, status=400)
        if request.content_type != "application/json":
            return web.json_response({"error": "application_json_required"}, status=415)

        try:
            raw_body = await request.read()
            headers = BrokerAuthHeaders(
                key_id=request.headers.get("X-Grox-Key-Id", ""),
                timestamp=request.headers.get("X-Grox-Timestamp", ""),
                nonce=request.headers.get("X-Grox-Nonce", ""),
                signature=request.headers.get("X-Grox-Signature", ""),
            )
            principal = await authenticate_broker_request(
                headers,
                method=request.method,
                path=request.raw_path,
                body=raw_body,
                credential_lookup=credential_lookup,
                consume_nonce=consume_nonce,
            )
        except BrokerAuthenticationUnavailable:
            return web.json_response(
                {"error": "authentication_dependency_unavailable"}, status=503
            )
        except (ValueError, UnicodeDecodeError):
            return web.json_response({"error": "authentication_failed"}, status=401)
        except web.HTTPRequestEntityTooLarge:
            return web.json_response({"error": "request_too_large"}, status=413)

        try:
            payload = json.loads(raw_body)
            submission = QAJobSubmission.from_mapping(payload)
        except (json.JSONDecodeError, UnicodeDecodeError, TypeError, ValueError):
            return web.json_response({"error": "invalid_job_submission"}, status=400)

        try:
            result = await enqueue_job(principal.tenant_id, submission)
        except Exception:
            # Never return database/provider exception text to an API caller.
            return web.json_response({"error": "broker_temporarily_unavailable"}, status=503)

        if (
            not isinstance(result, Mapping)
            or set(result) != {"job_id", "status", "artifact_sha256"}
            or not all(isinstance(result[field], str) for field in result)
            or result["status"] != "QUEUED"
            or result["artifact_sha256"] != submission.artifact_sha256
        ):
            return web.json_response({"error": "invalid_broker_enqueue_result"}, status=502)

        return web.json_response(dict(result), status=202)

    app = web.Application(client_max_size=MAX_REQUEST_BYTES)
    app.router.add_post(JOBS_PATH, create_job)
    return app
