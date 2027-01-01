"""Short-lived, identity-checked asyncpg adapter for tenant Neon owner SQL."""
from __future__ import annotations

import re
from typing import Any, Mapping
from urllib.parse import parse_qsl, unquote, urlsplit


async def _create_pool(**kwargs: Any) -> Any:
    import asyncpg
    return await asyncpg.create_pool(**kwargs)


class NeonOwnerSqlError(RuntimeError):
    """Safe error that never includes a DSN or provider/database response."""


class NeonOwnerSqlSession:
    """One bounded owner connection for role inspection and SQL execution."""

    def __init__(
        self, *, connection_uri: str, expected_hostname: str,
        expected_database: str, expected_owner_role: str,
        command_timeout: float = 15.0,
    ) -> None:
        if not isinstance(connection_uri, str) or len(connection_uri) > 8192:
            raise ValueError("A valid in-memory Neon owner URI is required.")
        if (
            not isinstance(expected_hostname, str)
            or not re.fullmatch(
                r"ep-[a-z0-9-]+(?:-pooler)?\\.[a-z0-9-]+\\.aws\\.neon\\.tech",
                expected_hostname,
            )
        ):
            raise ValueError("The expected Neon hostname is invalid.")
        if not isinstance(expected_database, str) or not expected_database:
            raise ValueError("The expected database is invalid.")
        if not isinstance(expected_owner_role, str) or not expected_owner_role:
            raise ValueError("The expected owner role is invalid.")
        if not isinstance(command_timeout, (int, float)) or not 1 <= command_timeout <= 60:
            raise ValueError("The SQL command timeout is outside the permitted range.")
        try:
            parsed = urlsplit(connection_uri)
            query_pairs = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
            query_values = dict(query_pairs)
            query_keys = [key for key, _ in query_pairs]
            identity_ok = (
                parsed.scheme in {"postgres", "postgresql"}
                and parsed.hostname == expected_hostname
                and parsed.port in (None, 5432)
                and parsed.fragment == ""
                and unquote(parsed.path.lstrip("/")) == expected_database
                and unquote(parsed.username or "") == expected_owner_role
                and bool(parsed.password)
                and query_values.get("sslmode") == "require"
                and set(query_values).issubset({"sslmode", "channel_binding"})
                and query_values.get("channel_binding", "require") == "require"
                and len(query_keys) == len(set(query_keys))
            )
        except (ValueError, UnicodeError):
            identity_ok = False
        if not identity_ok:
            raise ValueError("The owner URI does not match the expected tenant identity.")
        self._uri = connection_uri
        self._expected_hostname = expected_hostname
        self._expected_database = expected_database
        self._expected_owner_role = expected_owner_role
        self._command_timeout = float(command_timeout)
        self._pool: Any = None

    async def __aenter__(self) -> "NeonOwnerSqlSession":
        try:
            self._pool = await _create_pool(
                dsn=self._uri, min_size=1, max_size=1,
                command_timeout=self._command_timeout,
                server_settings={"application_name": "grox-tenant-role-provisioner"},
            )
            async with self._pool.acquire() as connection:
                identity = await connection.fetchrow(
                    "SELECT current_user AS role_name, current_database() AS database_name"
                )
                if (
                    not isinstance(identity, Mapping)
                    or identity.get("role_name") != self._expected_owner_role
                    or identity.get("database_name") != self._expected_database
                ):
                    raise NeonOwnerSqlError("Neon owner connection identity verification failed.")
            return self
        except NeonOwnerSqlError:
            await self._close_pool()
            raise
        except Exception:
            await self._close_pool()
            raise NeonOwnerSqlError("Neon owner connection could not be established.") from None

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        await self._close_pool()

    async def _close_pool(self) -> None:
        pool, self._pool = self._pool, None
        if pool is not None:
            try:
                await pool.close()
            except Exception:
                pass

    async def execute_sql(self, statement: str) -> None:
        if self._pool is None or not isinstance(statement, str) or not statement:
            raise NeonOwnerSqlError("Neon owner SQL session is not ready.")
        try:
            async with self._pool.acquire() as connection:
                await connection.execute(statement)
        except Exception:
            raise NeonOwnerSqlError("Neon owner SQL statement failed.") from None

    async def create_runtime_role(self, role_name: str, temporary_password: str) -> None:
        """Create NOLOGIN role with password supplied only as bound parameters."""
        if self._pool is None:
            raise NeonOwnerSqlError("Neon owner SQL session is not ready.")
        if not isinstance(role_name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", role_name):
            raise NeonOwnerSqlError("Runtime role name is invalid.")
        if not isinstance(temporary_password, str) or not 32 <= len(temporary_password) <= 256:
            raise NeonOwnerSqlError("Temporary role credential is invalid.")
        try:
            async with self._pool.acquire() as connection:
                async with connection.transaction():
                    await connection.fetchval(
                        "SELECT set_config('grox.bootstrap.role_name', $1, true)",
                        role_name,
                    )
                    await connection.fetchval(
                        "SELECT set_config('grox.bootstrap.password', $1, true)",
                        temporary_password,
                    )
                    await connection.execute(
                        """
                        DO $grox_bootstrap$
                        BEGIN
                            EXECUTE format(
                                'CREATE ROLE %I NOLOGIN PASSWORD %L',
                                current_setting('grox.bootstrap.role_name'),
                                current_setting('grox.bootstrap.password')
                            );
                        END;
                        $grox_bootstrap$
                        """
                    )
        except Exception:
            raise NeonOwnerSqlError("Runtime role creation failed.") from None

    async def inspect_role(self, *, role_name: str) -> Mapping[str, Any]:
        if self._pool is None or not isinstance(role_name, str) or not role_name:
            raise NeonOwnerSqlError("Neon owner SQL session is not ready.")
        try:
            async with self._pool.acquire() as connection:
                row = await connection.fetchrow(
                    """
                    SELECT
                        role.oid IS NOT NULL AS exists,
                        COALESCE(role.rolcanlogin, FALSE) AS can_login,
                        COALESCE(role.rolsuper, FALSE) AS superuser,
                        COALESCE(role.rolcreatedb, FALSE) AS create_db,
                        COALESCE(role.rolcreaterole, FALSE) AS create_role,
                        COALESCE(role.rolbypassrls, FALSE) AS bypass_rls,
                        COALESCE(
                            ARRAY(
                                SELECT DISTINCT related.rolname
                                FROM (
                                    SELECT membership.roleid AS related_oid
                                    FROM pg_auth_members AS membership
                                    WHERE membership.member = role.oid
                                    UNION ALL
                                    SELECT membership.member AS related_oid
                                    FROM pg_auth_members AS membership
                                    WHERE membership.roleid = role.oid
                                ) AS related_roles
                                JOIN pg_roles AS related ON related.oid = related_roles.related_oid
                                ORDER BY related.rolname
                            ),
                            ARRAY[]::name[]
                        ) AS memberships
                    FROM (SELECT $1::name AS requested_name) AS requested
                    LEFT JOIN pg_roles AS role ON role.rolname = requested.requested_name
                    """,
                    role_name,
                )
                if row is None:
                    raise NeonOwnerSqlError("PostgreSQL role inspection returned no result.")
                result = dict(row)
                memberships = result.get("memberships")
                if not isinstance(memberships, (list, tuple)):
                    raise NeonOwnerSqlError("PostgreSQL role membership state is unknown.")
                return {
                    "exists": result["exists"], "can_login": result["can_login"],
                    "superuser": result["superuser"], "create_db": result["create_db"],
                    "create_role": result["create_role"], "bypass_rls": result["bypass_rls"],
                    "memberships": list(memberships),
                }
        except NeonOwnerSqlError:
            raise
        except Exception:
            raise NeonOwnerSqlError("PostgreSQL role inspection failed.") from None
