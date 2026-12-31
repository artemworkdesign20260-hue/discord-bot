"""Bounded identity and read/write smoke test for a tenant Neon runtime role."""
from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, unquote, urlsplit


Connect = Callable[..., Awaitable[Any]]
SMOKE_VALUE = 8675309


def _uri_matches(
    uri: str, *, expected_hostname: str, expected_role: str, expected_database: str
) -> bool:
    if not isinstance(uri, str) or not 1 <= len(uri) <= 8192:
        return False
    try:
        parsed = urlsplit(uri)
        return (
            parsed.scheme in {"postgres", "postgresql"}
            and parsed.hostname == expected_hostname
            and unquote(parsed.username or "") == expected_role
            and bool(parsed.password)
            and unquote(parsed.path.lstrip("/")) == expected_database
            and parse_qs(parsed.query).get("sslmode") == ["require"]
        )
    except (ValueError, UnicodeError):
        return False


async def verify_neon_runtime_connection(
    uri: str,
    *,
    expected_hostname: str,
    expected_role: str,
    expected_database: str,
    connect: Connect | None = None,
) -> bool:
    """Verify exact endpoint/role/database and perform a rolled-back temp-table write."""
    if not _uri_matches(
        uri,
        expected_hostname=expected_hostname,
        expected_role=expected_role,
        expected_database=expected_database,
    ):
        return False
    if connect is None:
        import asyncpg
        connect = asyncpg.connect

    connection = None
    try:
        connection = await connect(uri, timeout=10, command_timeout=10)
        async with connection.transaction():
            identity = await connection.fetchrow(
                "SELECT current_user AS role_name, current_database() AS database_name"
            )
            if (
                identity is None
                or identity["role_name"] != expected_role
                or identity["database_name"] != expected_database
            ):
                return False
            await connection.execute(
                "CREATE TEMP TABLE grox_runtime_connection_smoke "
                "(value INTEGER NOT NULL) ON COMMIT DROP"
            )
            await connection.execute(
                "INSERT INTO grox_runtime_connection_smoke (value) VALUES ($1)",
                SMOKE_VALUE,
            )
            stored = await connection.fetchval(
                "SELECT value FROM grox_runtime_connection_smoke"
            )
            return stored == SMOKE_VALUE
    except asyncio.CancelledError:
        raise
    except Exception:
        return False
    finally:
        if connection is not None:
            try:
                await connection.close()
            except Exception:
                pass
