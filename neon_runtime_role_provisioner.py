"""Least-privilege Neon runtime role provisioning.

The owner connection and generated application URI are passed only through
in-memory callbacks. Neither URI nor either password is returned or persisted.
"""
from __future__ import annotations

import asyncio
import re
import secrets
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping
from urllib.parse import parse_qs, unquote, urlsplit


class NeonRuntimeRoleError(RuntimeError):
    """Safe-to-display error without SQL, credentials, or provider response data."""


@dataclass(frozen=True)
class NeonRuntimeRole:
    role_name: str
    branch_id: str
    database_name: str


ExecuteSql = Callable[[str], Awaitable[Any]]
CreateRuntimeRole = Callable[[str, str], Awaitable[Any]]
ResetPassword = Callable[..., Awaitable[Mapping[str, Any]]]
WaitOperations = Callable[..., Awaitable[tuple[str, ...] | list[str]]]
PersistOperations = Callable[..., Awaitable[bool]]
InspectRole = Callable[..., Awaitable[Mapping[str, Any]]]
GetConnectionUri = Callable[..., Awaitable[str]]
VerifyConnection = Callable[[str], Awaitable[bool]]
DeliverConnectionUri = Callable[[str], Awaitable[bool]]


_IDENTIFIER = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")
_OPERATION_ID = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z"
)


def _identifier(value: str, field: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValueError(f"{field} must be a lowercase PostgreSQL identifier.")
    return '"' + value + '"'


def _connection_uri_matches(
    uri: str, role_name: str, database_name: str, expected_hostname: str
) -> bool:
    if not isinstance(uri, str) or len(uri) > 8192:
        return False
    try:
        parsed = urlsplit(uri)
        return (
            parsed.scheme in {"postgres", "postgresql"}
            and bool(parsed.hostname)
            and parsed.hostname == expected_hostname
            and unquote(parsed.username or "") == role_name
            and bool(parsed.password)
            and unquote(parsed.path.lstrip("/")) == database_name
            and parse_qs(parsed.query).get("sslmode") == ["require"]
        )
    except (ValueError, UnicodeError):
        return False


async def provision_neon_runtime_role(
    *,
    project_id: str,
    branch_id: str,
    database_name: str,
    schema_name: str,
    database_owner_role: str,
    expected_hostname: str,
    role_name: str,
    execute_sql: ExecuteSql,
    create_role: CreateRuntimeRole,
    inspect_role: InspectRole,
    reset_password: ResetPassword,
    wait_for_operations: WaitOperations,
    persist_operation_ids: PersistOperations,
    mark_reset_intent: Callable[..., Awaitable[bool]],
    get_connection_uri: GetConnectionUri,
    verify_connection: VerifyConnection,
    deliver_connection_uri: DeliverConnectionUri,
    resume_operation_ids: tuple[str, ...] | list[str] = (),
    ensure_live_lease: Callable[[], Awaitable[bool]],
) -> NeonRuntimeRole:
    """Create a NOLOGIN role, scope grants, rotate its password, verify, then deliver.

    create_role must use parameter-bound, transaction-local secret transport;
    it must never interpolate the temporary password into SQL text.
    """
    if not isinstance(project_id, str) or not re.fullmatch(r"[a-z0-9-]{1,60}", project_id):
        raise ValueError("project_id is invalid.")
    if not isinstance(branch_id, str) or not re.fullmatch(r"br-[a-z0-9-]{1,60}", branch_id):
        raise ValueError("branch_id is invalid.")
    db = _identifier(database_name, "database_name")
    schema = _identifier(schema_name, "schema_name")
    owner = _identifier(database_owner_role, "database_owner_role")
    if (
        not isinstance(expected_hostname, str)
        or not re.fullmatch(
            r"ep-[a-z0-9-]+(?:-pooler)?\.[a-z0-9-]+\.aws\.neon\.tech",
            expected_hostname,
        )
    ):
        raise ValueError("expected_hostname must identify the tenant's Neon endpoint.")
    role = _identifier(role_name, "role_name")
    callbacks = (
        execute_sql, create_role, inspect_role, reset_password, persist_operation_ids,
        wait_for_operations, mark_reset_intent, get_connection_uri, verify_connection, deliver_connection_uri, ensure_live_lease,
    )
    if any(not callable(callback) for callback in callbacks):
        raise TypeError("All runtime role provisioning callbacks must be callable.")

    if not isinstance(resume_operation_ids, (tuple, list)) or len(resume_operation_ids) > 20:
        raise ValueError("resume_operation_ids must be a tuple/list of at most 20 IDs.")
    resumed_ids: list[str] = []
    for operation_id in resume_operation_ids:
        if not isinstance(operation_id, str) or not _OPERATION_ID.fullmatch(operation_id):
            raise ValueError("resume_operation_ids contains an invalid operation ID.")
        if operation_id not in resumed_ids:
            resumed_ids.append(operation_id)
    if len(resumed_ids) != len(resume_operation_ids):
        raise ValueError("resume_operation_ids must not contain duplicates.")

    temporary_password = secrets.token_urlsafe(36)
    login_may_be_enabled = False
    completed = False

    async def require_live_lease() -> None:
        if await ensure_live_lease() is not True:
            raise NeonRuntimeRoleError(
                "Tenant credential lease was lost before a provider or database mutation."
            )

    async def execute_sql_with_lease(statement: str) -> Any:
        await require_live_lease()
        return await execute_sql(statement)

    async def create_role_with_lease(name: str, password: str) -> Any:
        await require_live_lease()
        return await create_role(name, password)

    try:
        role_state = await inspect_role(role_name=role_name)
        if not isinstance(role_state, Mapping):
            raise NeonRuntimeRoleError("Runtime role inspection returned malformed state.")
        exists = role_state.get("exists")
        if type(exists) is not bool:
            raise NeonRuntimeRoleError("Runtime role existence could not be established.")
        if exists:
            forbidden_flags = ("superuser", "create_db", "create_role", "bypass_rls")
            if any(role_state.get(flag) is not False for flag in forbidden_flags):
                raise NeonRuntimeRoleError("Existing runtime role has unsafe PostgreSQL privileges.")
            memberships = role_state.get("memberships")
            if not isinstance(memberships, (list, tuple)) or memberships:
                raise NeonRuntimeRoleError("Existing runtime role has unreviewed role memberships.")
            if role_state.get("can_login") is True:
                await execute_sql_with_lease(f"ALTER ROLE {role} NOLOGIN")
            elif role_state.get("can_login") is not False:
                raise NeonRuntimeRoleError("Existing runtime role login state is unknown.")
        else:
            # Password is passed separately to the owner adapter, never embedded
            # in SQL text or included in a command string.
            await create_role_with_lease(role_name, temporary_password)

        await execute_sql_with_lease(f"GRANT CONNECT ON DATABASE {db} TO {role}")
        await execute_sql_with_lease(f"GRANT USAGE ON SCHEMA {schema} TO {role}")
        await execute_sql_with_lease(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {schema} TO {role}"
        )
        await execute_sql_with_lease(
            f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {schema} TO {role}"
        )
        await execute_sql_with_lease(
            f"ALTER DEFAULT PRIVILEGES FOR ROLE {owner} IN SCHEMA {schema} "
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {role}"
        )
        await execute_sql_with_lease(
            f"ALTER DEFAULT PRIVILEGES FOR ROLE {owner} IN SCHEMA {schema} "
            f"GRANT USAGE, SELECT ON SEQUENCES TO {role}"
        )

        if resumed_ids:
            # Operation IDs were durably persisted before the previous worker
            # stopped. Resume polling without issuing another password-reset POST.
            operation_ids = resumed_ids
        else:
            # Persist a one-shot intent before the non-idempotent provider request.
            # An ambiguous POST without saved operation IDs is never retried.
            if await mark_reset_intent(
                project_id=project_id, branch_id=branch_id, role_name=role_name
            ) is not True:
                raise NeonRuntimeRoleError(
                    "Credential reset is already attempted or its durable intent was not recorded."
                )

            await require_live_lease()
            reset_result = await reset_password(
                project_id=project_id, branch_id=branch_id, role_name=role_name
            )
            reset_role = reset_result.get("role") if isinstance(reset_result, Mapping) else None
            if not isinstance(reset_role, Mapping) or reset_role.get("name") != role_name:
                raise NeonRuntimeRoleError("Neon password reset returned an unexpected role identity.")
            operations = reset_result.get("operations") if isinstance(reset_result, Mapping) else None
            operation_ids = []
            if not isinstance(operations, list):
                raise NeonRuntimeRoleError("Neon password reset returned no operation list.")
            for operation in operations:
                operation_id = operation.get("id") if isinstance(operation, Mapping) else None
                if not isinstance(operation_id, str) or not _OPERATION_ID.fullmatch(operation_id):
                    raise NeonRuntimeRoleError("Neon password reset returned an invalid operation ID.")
                if operation_id not in operation_ids:
                    operation_ids.append(operation_id)
            if not operation_ids or len(operation_ids) > 20:
                raise NeonRuntimeRoleError("Neon password reset operations are incomplete.")

            if await persist_operation_ids(
                project_id=project_id, branch_id=branch_id, role_name=role_name,
                operation_ids=tuple(operation_ids),
            ) is not True:
                raise NeonRuntimeRoleError("Credential operation IDs were not durably recorded.")

        statuses = await wait_for_operations(
            project_id=project_id, operation_ids=tuple(operation_ids)
        )
        if (
            not isinstance(statuses, (tuple, list))
            or len(statuses) != len(operation_ids)
            or any(status not in {"finished", "skipped"} for status in statuses)
        ):
            raise NeonRuntimeRoleError("Neon password reset did not reach a successful terminal state.")

        if await ensure_live_lease() is not True:
            raise NeonRuntimeRoleError("Tenant credential lease was lost before enabling login.")

        login_may_be_enabled = True
        await execute_sql_with_lease(f"ALTER ROLE {role} LOGIN")

        uri = await get_connection_uri(
            project_id=project_id,
            branch_id=branch_id,
            database_name=database_name,
            role_name=role_name,
        )
        if not _connection_uri_matches(
            uri, role_name, database_name, expected_hostname
        ):
            raise NeonRuntimeRoleError("Neon returned a connection URI with an unexpected identity.")

        # The self-test may perform database writes. Fence it immediately
        # before connecting so a stale worker cannot mutate tenant data.
        await require_live_lease()
        if await verify_connection(uri) is not True:
            raise NeonRuntimeRoleError("Runtime database read/write self-test failed.")
        if await ensure_live_lease() is not True:
            raise NeonRuntimeRoleError("Tenant credential lease was lost before secret delivery.")
        if await deliver_connection_uri(uri) is not True:
            raise NeonRuntimeRoleError("Secure Render credential delivery was not confirmed.")

        completed = True
        return NeonRuntimeRole(role_name=role_name, branch_id=branch_id, database_name=database_name)
    except asyncio.CancelledError:
        raise
    except NeonRuntimeRoleError:
        raise
    except Exception:
        raise NeonRuntimeRoleError(
            "Runtime role provisioning failed; credentials were not returned."
        ) from None
    finally:
        if login_may_be_enabled and not completed:
            try:
                # A stale worker must not mutate the role after its lease has
                # expired: a newer worker may already have rotated and enabled
                # the same tenant role. Cleanup is therefore fenced too.
                await asyncio.shield(execute_sql_with_lease(f"ALTER ROLE {role} NOLOGIN"))
            except BaseException:
                pass
