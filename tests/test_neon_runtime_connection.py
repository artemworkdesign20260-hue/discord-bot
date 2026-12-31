from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from neon_runtime_connection import (
    SMOKE_VALUE,
    verify_neon_runtime_connection,
)


HOST = "ep-test.us-east-2.aws.neon.tech"
ROLE = "grox_runtime_921"
DATABASE = "neondb"
URI = f"postgresql://{ROLE}:secret@{HOST}/{DATABASE}?sslmode=require"


class FakeTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeConnection:
    def __init__(self, *, role=ROLE, database=DATABASE, stored=SMOKE_VALUE):
        self.role = role
        self.database = database
        self.stored = stored
        self.executed = []
        self.closed = False

    def transaction(self):
        return FakeTransaction()

    async def fetchrow(self, query):
        return {"role_name": self.role, "database_name": self.database}

    async def execute(self, query, *args):
        self.executed.append((query, args))

    async def fetchval(self, query):
        return self.stored

    async def close(self):
        self.closed = True


class NeonRuntimeConnectionSmokeTests(IsolatedAsyncioTestCase):
    async def test_exact_identity_and_real_temp_table_write_succeed(self):
        connection = FakeConnection()
        connect = AsyncMock(return_value=connection)
        result = await verify_neon_runtime_connection(
            URI,
            expected_hostname=HOST,
            expected_role=ROLE,
            expected_database=DATABASE,
            connect=connect,
        )
        self.assertTrue(result)
        connect.assert_awaited_once_with(URI, timeout=10, command_timeout=10)
        self.assertIn("CREATE TEMP TABLE", connection.executed[0][0])
        self.assertIn("INSERT INTO", connection.executed[1][0])
        self.assertEqual(connection.executed[1][1], (SMOKE_VALUE,))
        self.assertTrue(connection.closed)

    async def test_wrong_endpoint_role_database_or_ssl_is_rejected_before_connect(self):
        connect = AsyncMock()
        invalid = (
            URI.replace(HOST, "ep-other.us-east-2.aws.neon.tech"),
            URI.replace(ROLE, "neondb_owner"),
            URI.replace("/neondb?", "/otherdb?"),
            URI.replace("?sslmode=require", ""),
        )
        for uri in invalid:
            with self.subTest(uri=uri):
                self.assertFalse(await verify_neon_runtime_connection(
                    uri,
                    expected_hostname=HOST,
                    expected_role=ROLE,
                    expected_database=DATABASE,
                    connect=connect,
                ))
        connect.assert_not_awaited()

    async def test_server_reported_identity_mismatch_fails_and_closes(self):
        connection = FakeConnection(role="neondb_owner")
        result = await verify_neon_runtime_connection(
            URI,
            expected_hostname=HOST,
            expected_role=ROLE,
            expected_database=DATABASE,
            connect=AsyncMock(return_value=connection),
        )
        self.assertFalse(result)
        self.assertEqual(connection.executed, [])
        self.assertTrue(connection.closed)

    async def test_failed_write_fails_closed_and_closes(self):
        connection = FakeConnection(stored=0)
        result = await verify_neon_runtime_connection(
            URI,
            expected_hostname=HOST,
            expected_role=ROLE,
            expected_database=DATABASE,
            connect=AsyncMock(return_value=connection),
        )
        self.assertFalse(result)
        self.assertTrue(connection.closed)

    async def test_connection_errors_return_false_without_leaking_details(self):
        async def broken_connect(*args, **kwargs):
            raise RuntimeError("secret connection details")
        result = await verify_neon_runtime_connection(
            URI,
            expected_hostname=HOST,
            expected_role=ROLE,
            expected_database=DATABASE,
            connect=broken_connect,
        )
        self.assertFalse(result)
