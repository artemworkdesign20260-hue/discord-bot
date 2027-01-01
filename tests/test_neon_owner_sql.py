from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from neon_owner_sql import NeonOwnerSqlError, NeonOwnerSqlSession


URI = "postgresql://neondb_owner:secret@ep-example.us-east-2.aws.neon.tech/neondb?sslmode=require"
HOST = "ep-example.us-east-2.aws.neon.tech"


class FakeTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None


class FakeConnection:
    def __init__(self, identity=None, role=None):
        self.identity = identity or {"role_name": "neondb_owner", "database_name": "neondb"}
        self.role = role or {
            "exists": True, "can_login": False, "superuser": False,
            "create_db": False, "create_role": False, "bypass_rls": False,
            "memberships": [],
        }
        self.executed = []
        self.fetches = []
        self.fetchvals = []

    def transaction(self):
        return FakeTransaction()

    async def fetchval(self, query, *args):
        self.fetchvals.append((query, args))
        return args[0] if args else None

    async def fetchrow(self, query, *args):
        self.fetches.append((query, args))
        if "current_user" in query:
            return self.identity
        return self.role

    async def execute(self, statement):
        self.executed.append(statement)


class FakeAcquire:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, *args):
        return None


class FakePool:
    def __init__(self, connection):
        self.connection = connection
        self.closed = False

    def acquire(self):
        return FakeAcquire(self.connection)

    async def close(self):
        self.closed = True


class NeonOwnerSqlAdapterTests(IsolatedAsyncioTestCase):
    async def test_opens_verifies_owner_and_database_and_closes_pool(self):
        connection = FakeConnection()
        pool = FakePool(connection)
        with patch("neon_owner_sql._create_pool", new=AsyncMock(return_value=pool)) as create:
            async with NeonOwnerSqlSession(
                connection_uri=URI, expected_hostname=HOST,
                expected_database="neondb", expected_owner_role="neondb_owner",
            ) as session:
                self.assertIsNotNone(session)
            create.assert_awaited_once()
        self.assertTrue(pool.closed)
        kwargs = create.await_args.kwargs
        self.assertEqual(kwargs["dsn"], URI)
        self.assertEqual(kwargs["min_size"], 1)
        self.assertEqual(kwargs["max_size"], 1)
        self.assertEqual(kwargs["server_settings"]["application_name"], "grox-tenant-role-provisioner")

    async def test_rejects_wrong_owner_identity_and_closes_pool(self):
        pool = FakePool(FakeConnection(identity={
            "role_name": "neondb_owner", "database_name": "otherdb"
        }))
        with patch("neon_owner_sql._create_pool", new=AsyncMock(return_value=pool)):
            with self.assertRaises(NeonOwnerSqlError) as error:
                async with NeonOwnerSqlSession(
                    connection_uri=URI, expected_hostname=HOST,
                    expected_database="neondb", expected_owner_role="neondb_owner",
                ):
                    self.fail("untrusted owner identity must not enter the session")
        self.assertNotIn("secret", str(error.exception))
        self.assertTrue(pool.closed)

    async def test_rejects_wrong_endpoint_role_database_or_ssl_before_connect(self):
        invalid = (
            ("postgresql://neondb_owner:secret@attacker.example/neondb?sslmode=require", HOST, "neondb", "neondb_owner"),
            (URI, "attacker.neon.tech", "neondb", "neondb_owner"),
            (URI, "ep-other.us-east-2.azure.neon.tech", "neondb", "neondb_owner"),
            (URI, "other.neon.tech", "neondb", "neondb_owner"),
            (URI, HOST, "otherdb", "neondb_owner"),
            ("postgresql://wrong:secret@ep-example.us-east-2.aws.neon.tech/neondb?sslmode=require", HOST, "neondb", "neondb_owner"),
            ("postgresql://neondb_owner:secret@ep-example.us-east-2.aws.neon.tech/neondb", HOST, "neondb", "neondb_owner"),
            ("postgresql://neondb_owner:secret@ep-example.us-east-2.aws.neon.tech/neondb?sslmode=require&sslmode=disable", HOST, "neondb", "neondb_owner"),
            ("postgresql://neondb_owner:secret@ep-example.us-east-2.aws.neon.tech:6543/neondb?sslmode=require", HOST, "neondb", "neondb_owner"),
            ("postgresql://neondb_owner:secret@ep-example.us-east-2.aws.neon.tech/neondb?sslmode=require&host=attacker.example", HOST, "neondb", "neondb_owner"),
            ("postgresql://neondb_owner:secret@ep-example.us-east-2.aws.neon.tech/neondb?sslmode=require&channel_binding=disable", HOST, "neondb", "neondb_owner"),
        )
        with patch("neon_owner_sql._create_pool", new=AsyncMock()) as create:
            for uri, host, database, role in invalid:
                with self.subTest(uri=uri), self.assertRaises(ValueError):
                    NeonOwnerSqlSession(
                        connection_uri=uri, expected_hostname=host,
                        expected_database=database, expected_owner_role=role,
                    )
            create.assert_not_awaited()

    async def test_inspects_privileges_and_role_memberships_with_bound_name(self):
        connection = FakeConnection(role={
            "exists": True, "can_login": True, "superuser": False,
            "create_db": False, "create_role": False, "bypass_rls": False,
            "memberships": ["app_group"],
        })
        pool = FakePool(connection)
        with patch("neon_owner_sql._create_pool", new=AsyncMock(return_value=pool)):
            async with NeonOwnerSqlSession(
                connection_uri=URI, expected_hostname=HOST,
                expected_database="neondb", expected_owner_role="neondb_owner",
            ) as session:
                state = await session.inspect_role(role_name="grox_runtime_921")
        self.assertEqual(state["memberships"], ["app_group"])
        self.assertTrue(state["can_login"])
        query, args = connection.fetches[1]
        self.assertIn("pg_auth_members", query)
        self.assertIn("WHERE membership.member = role.oid", query)
        self.assertIn("WHERE membership.roleid = role.oid", query)
        self.assertEqual(args, ("grox_runtime_921",))

    async def test_absent_role_returns_explicit_safe_state(self):
        connection = FakeConnection(role={
            "exists": False, "can_login": False, "superuser": False,
            "create_db": False, "create_role": False, "bypass_rls": False,
            "memberships": [],
        })
        pool = FakePool(connection)
        with patch("neon_owner_sql._create_pool", new=AsyncMock(return_value=pool)):
            async with NeonOwnerSqlSession(
                connection_uri=URI, expected_hostname=HOST,
                expected_database="neondb", expected_owner_role="neondb_owner",
            ) as session:
                state = await session.inspect_role(role_name="grox_runtime_921")
        self.assertIs(state["exists"], False)
        self.assertEqual(state["memberships"], [])


    async def test_create_runtime_role_uses_bound_password_and_secret_free_ddl(self):
        connection = FakeConnection()
        pool = FakePool(connection)
        password = "temporary-password-value-that-is-not-sql-text"
        with patch("neon_owner_sql._create_pool", new=AsyncMock(return_value=pool)):
            async with NeonOwnerSqlSession(
                connection_uri=URI, expected_hostname=HOST,
                expected_database="neondb", expected_owner_role="neondb_owner",
            ) as session:
                await session.create_runtime_role("grox_runtime_921", password)
        self.assertEqual(len(connection.fetchvals), 2)
        self.assertEqual(connection.fetchvals[0][1], ("grox_runtime_921",))
        self.assertEqual(connection.fetchvals[1][1], (password,))
        ddl = connection.executed[0]
        self.assertIn("CREATE ROLE", ddl)
        self.assertIn("current_setting('grox.bootstrap.password')", ddl)
        self.assertNotIn(password, ddl)

    async def test_execute_sql_does_not_expose_driver_error_or_sql(self):
        connection = FakeConnection()
        connection.execute = AsyncMock(side_effect=RuntimeError("secret sql and dsn"))
        pool = FakePool(connection)
        with patch("neon_owner_sql._create_pool", new=AsyncMock(return_value=pool)):
            async with NeonOwnerSqlSession(
                connection_uri=URI, expected_hostname=HOST,
                expected_database="neondb", expected_owner_role="neondb_owner",
            ) as session:
                with self.assertRaises(NeonOwnerSqlError) as error:
                    await session.execute_sql("ALTER ROLE grox_runtime_921 NOLOGIN")
        self.assertNotIn("secret", str(error.exception))
        self.assertNotIn("ALTER ROLE", str(error.exception))
