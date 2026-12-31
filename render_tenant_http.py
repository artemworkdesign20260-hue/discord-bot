"""Bounded, host-pinned HTTP adapters for tenant Render deployment.

The API adapter never follows redirects and only talks to api.render.com.
The health adapter only probes HTTPS /health URLs on a verified onrender.com
service hostname and requires a JSON ready response.
"""
from __future__ import annotations

import json
import re
from typing import Any, Mapping
from urllib.parse import urlsplit

import aiohttp


RENDER_API_HOST = "api.render.com"
RENDER_API_PREFIX = "/v1/services/"
MAX_RESPONSE_BYTES = 64 * 1024
REQUEST_TIMEOUT_SECONDS = 20


def _allowed_render_api_url(url: str) -> bool:
    if not isinstance(url, str) or not 1 <= len(url) <= 2048:
        return False
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme == "https"
            and parsed.hostname == RENDER_API_HOST
            and parsed.port in (None, 443)
            and parsed.username is None
            and parsed.password is None
            and parsed.path.startswith(RENDER_API_PREFIX)
            and not parsed.fragment
        )
    except ValueError:
        return False


def _allowed_tenant_health_url(url: str) -> bool:
    if not isinstance(url, str) or not 1 <= len(url) <= 512:
        return False
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        return (
            parsed.scheme == "https"
            and re.fullmatch(r"[a-z0-9-]+\.onrender\.com", host) is not None
            and parsed.port in (None, 443)
            and parsed.username is None
            and parsed.password is None
            and parsed.path == "/health"
            and not parsed.query
            and not parsed.fragment
        )
    except ValueError:
        return False


def _ready_health_payload(payload: Any) -> bool:
    return (
        isinstance(payload, Mapping)
        and payload.get("status") == "ok"
        and payload.get("discord_ready") is True
    )


async def aiohttp_render_request_json(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str],
    params: Mapping[str, Any] | None = None,
    payload: Mapping[str, Any] | None = None,
) -> tuple[int, Any]:
    """Call only the Render service API; redirects and oversized bodies fail closed."""
    normalized_method = method.upper() if isinstance(method, str) else ""
    if normalized_method not in {"GET", "POST"} or not _allowed_render_api_url(url):
        raise ValueError("Render API request target or method is not allowed.")
    if not isinstance(headers, Mapping):
        raise TypeError("Render API headers must be a mapping.")
    authorization = headers.get("Authorization")
    if not isinstance(authorization, str) or not authorization.startswith("Bearer ") or len(authorization) <= 7:
        raise ValueError("Render API bearer authorization is required.")

    timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.request(
            normalized_method,
            url,
            headers=dict(headers),
            params=dict(params or {}),
            json=dict(payload) if payload is not None else None,
            allow_redirects=False,
        ) as response:
            raw = await response.content.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ValueError("Render API response exceeded the size limit.")
            if not raw:
                return response.status, None
            try:
                decoded = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                decoded = None
            return response.status, decoded


async def aiohttp_tenant_health_check(url: str) -> bool:
    """Require a bounded, non-redirecting /health response from onrender.com."""
    if not _allowed_tenant_health_url(url):
        return False
    timeout = aiohttp.ClientTimeout(total=10)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                url,
                headers={"Accept": "application/json"},
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    return False
                raw = await response.content.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    return False
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    return False
                return _ready_health_payload(payload)
    except (aiohttp.ClientError, TimeoutError, ValueError):
        return False
