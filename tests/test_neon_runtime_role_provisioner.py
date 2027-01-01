from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from neon_runtime_role_provisioner import (
    NeonRuntimeRoleError,
    provision_neon_runtime_role,
)


PROJECT_ID = "project-921"
BRANCH_ID = "br-main-123456"
ROLE_NAME = "grox_runtime_921"
DATABASE_NAME = "neondb"
OPERATION_ID = "12345678-1234-4234-8234-123456789abc"
URI = (
    "postgresql://grox_runtime_921:temporary-secret@"
    "ep-example.us-east-2.aws.neon.tech/neondb?sslmode=require"
)


class NeonRuntimeRoleProvisionerTests(IsolatedAsyncioTestCase):
    def make_callbacks(self):
        execute_sql = AsyncMock()
        create_role = AsyncMock()
        inspect_role = AsyncMock(return_value={
            "exists": False, "can_login": False, "superuser": False,
            "create_db": False, "create_role": False, "bypass_rls": False,
            "memberships": [],
        })
        reset_password = AsyncMock(return_value={
            "role": {"name": ROLE_NAME},
            "operations": [{"id": OPERATION_ID}],
        })
        persist_operation_ids = AsyncMock(return_value=True)
        mark_reset_intent = AsyncMock(return_value=True)
        wait_for_operations = AsyncMock(return_value=("finished",))
        get_connection_uri = AsyncMock(return_value=URI)
        verify_connection = AsyncMock(return_value=True)
        deliver_connection_uri = AsyncMock(return_value=True)
        ensure_live_lease = AsyncMock(return_value=True)
        callbacks = {
            "execute_sql": execute_sql,
            "create_role": create_role,
            "inspect_role": inspect_role,
            "reset_password": reset_password,
            "persist_operation_ids": persist_operation_ids,
            "mark_reset_intent": mark_reset_intent,
            "wait_for_operations": wait_for_operations,
            "get_connection_uri": get_connection_uri,
            "verify_connection": verify_connection,
            "deliver_connection_uri": deliver_connection_uri,
            "ensure_live_lease": ensure_live_lease,
        }
        return callbacks

    async def provision(self, callbacks, **overrides):
        args = {
            "project_id": PROJECT_ID,
            "branch_id": BRANCH_ID,
            "database_name": DATABASE_NAME,
            "schema_name": "public",
            "database_owner_role": "neondb_owner",
            "expected_hostname": "ep-example.us-east-2.aws.neon.tech",
            "role_name": ROLE_NAME,
            **callbacks,
            **overrides,
        }
        return await provision_neon_runtime_role(**args)

    async def test_success_scopes_role_and_delivers_only_after_smoke_test(self):
        callbacks = self.make_callbacks()
        result = await self.provision(callbacks)

        self.assertEqual(result.role_name, ROLE_NAME)
        self.assertEqual(result.branch_id, BRANCH_ID)
        self.assertEqual(result.database_name, DATABASE_NAME)
        self.assertFalse(hasattr(result, "password"))
        self.assertFalse(hasattr(result, "connection_uri"))

        sql = [call.args[0] for call in callbacks["execute_sql"].await_args_list]
        callbacks["create_role"].assert_awaited_once()
        created_role, temporary_password = callbacks["create_role"].await_args.args
        self.assertEqual(created_role, ROLE_NAME)
        self.assertGreaterEqual(len(temporary_password), 32)
        self.assertNotIn(temporary_password, " ".join(sql))
        self.assertIn("GRANT CONNECT ON DATABASE", sql[0])
        self.assertIn("GRANT USAGE ON SCHEMA", sql[1])
        self.assertNotIn("CREATE ON SCHEMA", " ".join(sql))
        self.assertNotIn("CREATEDB", " ".join(sql))
        self.assertNotIn("CREATEROLE", " ".join(sql))
        self.assertIn("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES", sql[2])
        self.assertIn("GRANT USAGE, SELECT ON ALL SEQUENCES", sql[3])
        self.assertIn("ALTER DEFAULT PRIVILEGES FOR ROLE", sql[4])
        self.assertIn("ALTER DEFAULT PRIVILEGES FOR ROLE", sql[5])
        self.assertEqual(sql[6], 'ALTER ROLE "grox_runtime_921" LOGIN')

        callbacks["persist_operation_ids"].assert_awaited_once_with(
            project_id=PROJECT_ID, branch_id=BRANCH_ID, role_name=ROLE_NAME,
            operation_ids=(OPERATION_ID,),
        )
        callbacks["wait_for_operations"].assert_awaited_once_with(
            project_id=PROJECT_ID, operation_ids=(OPERATION_ID,)
        )
        callbacks["verify_connection"].assert_awaited_once_with(URI)
        callbacks["deliver_connection_uri"].assert_awaited_once_with(URI)

    async def test_existing_safe_no_login_role_is_reconciled_without_create(self):
        callbacks = self.make_callbacks()
        callbacks["inspect_role"].return_value = {
            "exists": True, "can_login": False, "superuser": False,
            "create_db": False, "create_role": False, "bypass_rls": False,
            "memberships": [],
        }
        await self.provision(callbacks)
        sql = [call.args[0] for call in callbacks["execute_sql"].await_args_list]
        self.assertFalse(any(statement.startswith('CREATE ROLE') for statement in sql))
        self.assertIn('GRANT CONNECT ON DATABASE "neondb"', sql[0])
        callbacks["reset_password"].assert_awaited_once()

    async def test_existing_login_role_is_disabled_before_password_rotation(self):
        callbacks = self.make_callbacks()
        callbacks["inspect_role"].return_value = {
            "exists": True, "can_login": True, "superuser": False,
            "create_db": False, "create_role": False, "bypass_rls": False,
            "memberships": [],
        }
        await self.provision(callbacks)
        sql = [call.args[0] for call in callbacks["execute_sql"].await_args_list]
        self.assertEqual(sql[0], 'ALTER ROLE "grox_runtime_921" NOLOGIN')
        callbacks["reset_password"].assert_awaited_once()

    async def test_existing_elevated_or_member_role_is_rejected(self):
        unsafe_states = (
            {"exists": True, "can_login": False, "superuser": True,
             "create_db": False, "create_role": False, "bypass_rls": False, "memberships": []},
            {"exists": True, "can_login": False, "superuser": False,
             "create_db": False, "create_role": False, "bypass_rls": False, "memberships": ["neon_superuser"]},
        )
        for state in unsafe_states:
            callbacks = self.make_callbacks()
            callbacks["inspect_role"].return_value = state
            with self.subTest(state=state), self.assertRaises(NeonRuntimeRoleError):
                await self.provision(callbacks)
            callbacks["execute_sql"].assert_not_awaited()
            callbacks["reset_password"].assert_not_awaited()

    async def test_unknown_existing_role_flags_fail_closed(self):
        callbacks = self.make_callbacks()
        callbacks["inspect_role"].return_value = {
            "exists": True, "can_login": False, "superuser": False,
            "create_db": False, "create_role": None, "bypass_rls": False,
            "memberships": [],
        }
        with self.assertRaises(NeonRuntimeRoleError):
            await self.provision(callbacks)
        callbacks["execute_sql"].assert_not_awaited()
        callbacks["create_role"].assert_not_awaited()
        callbacks["reset_password"].assert_not_awaited()

    async def test_unexpected_neon_reset_role_identity_fails_before_login(self):
        callbacks = self.make_callbacks()
        callbacks["reset_password"].return_value = {
            "role": {"name": "another_tenant_role"},
            "operations": [{"id": OPERATION_ID}],
        }
        with self.assertRaises(NeonRuntimeRoleError):
            await self.provision(callbacks)
        sql = [call.args[0] for call in callbacks["execute_sql"].await_args_list]
        self.assertFalse(any(statement.endswith(" LOGIN") for statement in sql))
        callbacks["get_connection_uri"].assert_not_awaited()

    async def test_rejects_role_identifier_injection_before_any_callback(self):
        callbacks = self.make_callbacks()
        with self.assertRaises(ValueError):
            await self.provision(callbacks, role_name='app"; DROP ROLE neondb_owner;--')
        callbacks["execute_sql"].assert_not_awaited()
        callbacks["reset_password"].assert_not_awaited()
        callbacks["persist_operation_ids"].assert_not_awaited()

    async def test_lease_expiring_after_role_creation_blocks_followup_grants(self):
        callbacks = self.make_callbacks()
        callbacks["ensure_live_lease"].side_effect = [True, False]
        with self.assertRaises(NeonRuntimeRoleError):
            await self.provision(callbacks)
        callbacks["create_role"].assert_awaited_once()
        callbacks["execute_sql"].assert_not_awaited()
        callbacks["reset_password"].assert_not_awaited()
        callbacks["get_connection_uri"].assert_not_awaited()
        callbacks["deliver_connection_uri"].assert_not_awaited()

    async def test_lost_lease_prevents_stale_worker_no_login_cleanup(self):
        callbacks = self.make_callbacks()
        checks = 0

        async def lease_is_live():
            nonlocal checks
            checks += 1
            # The worker loses its lease immediately before secret delivery,
            # after it has enabled LOGIN. Its finally block must not mutate
            # the role because a newer lease owner may now be reconciling it.
            return checks <= 10

        callbacks["ensure_live_lease"] = AsyncMock(side_effect=lease_is_live)
        with self.assertRaises(NeonRuntimeRoleError):
            await self.provision(callbacks)

        sql = [call.args[0] for call in callbacks["execute_sql"].await_args_list]
        self.assertIn('ALTER ROLE "grox_runtime_921" LOGIN', sql)
        self.assertFalse(any(statement.endswith(" NOLOGIN") for statement in sql))
        callbacks["deliver_connection_uri"].assert_not_awaited()
        self.assertGreaterEqual(checks, 11)

    async def test_lease_loss_before_database_self_test_blocks_connection(self):
        callbacks = self.make_callbacks()
        checks = 0

        async def lease_is_live():
            nonlocal checks
            checks += 1
            return checks <= 10

        callbacks["ensure_live_lease"] = AsyncMock(side_effect=lease_is_live)
        with self.assertRaises(NeonRuntimeRoleError):
            await self.provision(callbacks)

        callbacks["get_connection_uri"].assert_awaited_once()
        callbacks["verify_connection"].assert_not_awaited()
        callbacks["deliver_connection_uri"].assert_not_awaited()
        self.assertEqual(checks, 12)

    async def test_lost_lease_prevents_login_and_secret_delivery(self):
        callbacks = self.make_callbacks()
        callbacks["ensure_live_lease"].return_value = False
        with self.assertRaises(NeonRuntimeRoleError):
            await self.provision(callbacks)
        sql = [call.args[0] for call in callbacks["execute_sql"].await_args_list]
        self.assertFalse(any(statement.endswith(" LOGIN") for statement in sql))
        callbacks["get_connection_uri"].assert_not_awaited()
        callbacks["deliver_connection_uri"].assert_not_awaited()
        callbacks["ensure_live_lease"].assert_awaited_once()

    async def test_lease_loss_after_reset_intent_blocks_neon_reset_post(self):
        callbacks = self.make_callbacks()
        callbacks["ensure_live_lease"].side_effect = [True] * 7 + [False]
        with self.assertRaises(NeonRuntimeRoleError):
            await self.provision(callbacks)
        callbacks["mark_reset_intent"].assert_awaited_once()
        callbacks["reset_password"].assert_not_awaited()
        callbacks["persist_operation_ids"].assert_not_awaited()
        callbacks["get_connection_uri"].assert_not_awaited()
        callbacks["deliver_connection_uri"].assert_not_awaited()

    async def test_persisted_reset_operations_resume_without_second_reset_post(self):
        callbacks = self.make_callbacks()
        callbacks["inspect_role"].return_value = {
            "exists": True, "can_login": True, "superuser": False,
            "create_db": False, "create_role": False, "bypass_rls": False,
            "memberships": [],
        }
        result = await self.provision(callbacks, resume_operation_ids=(OPERATION_ID,))
        self.assertEqual(result.role_name, ROLE_NAME)
        callbacks["reset_password"].assert_not_awaited()
        callbacks["mark_reset_intent"].assert_not_awaited()
        callbacks["persist_operation_ids"].assert_not_awaited()
        callbacks["wait_for_operations"].assert_awaited_once_with(
            project_id=PROJECT_ID, operation_ids=(OPERATION_ID,)
        )
        sql = [call.args[0] for call in callbacks["execute_sql"].await_args_list]
        self.assertEqual(sql[0], 'ALTER ROLE "grox_runtime_921" NOLOGIN')
        self.assertEqual(sql[-1], 'ALTER ROLE "grox_runtime_921" LOGIN')

    async def test_resume_rejects_malformed_or_duplicate_operation_ids(self):
        for ids in (("bad",), (OPERATION_ID, OPERATION_ID)):
            callbacks = self.make_callbacks()
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                await self.provision(callbacks, resume_operation_ids=ids)
            callbacks["inspect_role"].assert_not_awaited()
            callbacks["reset_password"].assert_not_awaited()

    async def test_reset_post_is_blocked_when_durable_intent_cannot_be_recorded(self):
        callbacks = self.make_callbacks()
        callbacks["mark_reset_intent"].return_value = False
        with self.assertRaises(NeonRuntimeRoleError):
            await self.provision(callbacks)
        callbacks["reset_password"].assert_not_awaited()
        callbacks["persist_operation_ids"].assert_not_awaited()
        callbacks["wait_for_operations"].assert_not_awaited()
        callbacks["get_connection_uri"].assert_not_awaited()
        callbacks["deliver_connection_uri"].assert_not_awaited()

    async def test_invalid_operation_id_fails_closed_before_login(self):
        callbacks = self.make_callbacks()
        callbacks["reset_password"].return_value = {
            "operations": [{"id": "not-a-uuid"}]
        }
        with self.assertRaises(NeonRuntimeRoleError):
            await self.provision(callbacks)
        sql = [call.args[0] for call in callbacks["execute_sql"].await_args_list]
        self.assertFalse(any(statement.endswith(" LOGIN") for statement in sql))
        callbacks["get_connection_uri"].assert_not_awaited()
        callbacks["deliver_connection_uri"].assert_not_awaited()

    async def test_unpersisted_operation_ids_fail_before_waiting(self):
        callbacks = self.make_callbacks()
        callbacks["persist_operation_ids"].return_value = False
        with self.assertRaises(NeonRuntimeRoleError):
            await self.provision(callbacks)
        callbacks["wait_for_operations"].assert_not_awaited()
        callbacks["get_connection_uri"].assert_not_awaited()
        callbacks["deliver_connection_uri"].assert_not_awaited()

    async def test_retry_rotates_again_and_persists_new_operations_before_wait(self):
        callbacks = self.make_callbacks()
        first_id = OPERATION_ID
        second_id = "22345678-1234-4234-8234-123456789abc"
        callbacks["inspect_role"].return_value = {
            "exists": True, "can_login": False, "superuser": False,
            "create_db": False, "create_role": False, "bypass_rls": False,
            "memberships": [],
        }
        callbacks["reset_password"].side_effect = [
            {"role": {"name": ROLE_NAME}, "operations": [{"id": first_id}]},
            {"role": {"name": ROLE_NAME}, "operations": [{"id": second_id}]},
        ]
        sequence = []
        callbacks["persist_operation_ids"].side_effect = (
            lambda **kwargs: sequence.append(("persist", kwargs["operation_ids"])) or True
        )
        wait_results = [TimeoutError("simulated worker interruption"), ("finished",)]

        async def wait(**kwargs):
            sequence.append(("wait", kwargs["operation_ids"]))
            result = wait_results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        callbacks["wait_for_operations"] = AsyncMock(side_effect=wait)
        with self.assertRaises(NeonRuntimeRoleError):
            await self.provision(callbacks)

        # The first attempt leaves the role NOLOGIN. A fresh worker reconciles
        # that state, rotates again, appends the new operation ID, then waits.
        result = await self.provision(callbacks)
        self.assertEqual(result.role_name, ROLE_NAME)
        self.assertEqual(
            sequence,
            [
                ("persist", (first_id,)),
                ("wait", (first_id,)),
                ("persist", (second_id,)),
                ("wait", (second_id,)),
            ],
        )
        self.assertEqual(callbacks["reset_password"].await_count, 2)
        self.assertEqual(callbacks["persist_operation_ids"].await_count, 2)
        self.assertEqual(callbacks["wait_for_operations"].await_count, 2)

    async def test_failed_database_smoke_test_disables_login_and_skips_delivery(self):
        callbacks = self.make_callbacks()
        callbacks["verify_connection"].return_value = False
        with self.assertRaises(NeonRuntimeRoleError):
            await self.provision(callbacks)
        sql = [call.args[0] for call in callbacks["execute_sql"].await_args_list]
        self.assertEqual(sql[-1], 'ALTER ROLE "grox_runtime_921" NOLOGIN')
        callbacks["deliver_connection_uri"].assert_not_awaited()

    async def test_failed_render_delivery_disables_login(self):
        callbacks = self.make_callbacks()
        callbacks["deliver_connection_uri"].return_value = False
        with self.assertRaises(NeonRuntimeRoleError):
            await self.provision(callbacks)
        sql = [call.args[0] for call in callbacks["execute_sql"].await_args_list]
        self.assertEqual(sql[-1], 'ALTER ROLE "grox_runtime_921" NOLOGIN')

    async def test_ambiguous_login_command_failure_attempts_no_login_recovery(self):
        callbacks = self.make_callbacks()
        original_execute = callbacks["execute_sql"]

        async def execute_with_ambiguous_login(sql):
            await original_execute(sql)
            if sql.endswith(" LOGIN"):
                raise TimeoutError("simulated lost response")

        callbacks["execute_sql"] = AsyncMock(side_effect=execute_with_ambiguous_login)
        with self.assertRaises(NeonRuntimeRoleError):
            await self.provision(callbacks)
        sql = [call.args[0] for call in original_execute.await_args_list]
        self.assertEqual(sql[-1], 'ALTER ROLE "grox_runtime_921" NOLOGIN')
        callbacks["deliver_connection_uri"].assert_not_awaited()

    async def test_non_neon_host_and_missing_ssl_are_rejected(self):
        for uri in (
            "postgresql://grox_runtime_921:secret@attacker.example/neondb?sslmode=require",
            "postgresql://grox_runtime_921:secret@ep-example.us-east-2.aws.neon.tech/neondb",
        ):
            callbacks = self.make_callbacks()
            callbacks["get_connection_uri"].return_value = uri
            with self.subTest(uri=uri), self.assertRaises(NeonRuntimeRoleError):
                await self.provision(callbacks)
            sql = [call.args[0] for call in callbacks["execute_sql"].await_args_list]
            self.assertEqual(sql[-1], 'ALTER ROLE "grox_runtime_921" NOLOGIN')
            callbacks["verify_connection"].assert_not_awaited()
            callbacks["deliver_connection_uri"].assert_not_awaited()

    async def test_other_neon_endpoint_is_rejected_before_connection_test(self):
        callbacks = self.make_callbacks()
        callbacks["get_connection_uri"].return_value = (
            "postgresql://grox_runtime_921:secret@"
            "ep-other.us-east-2.aws.neon.tech/neondb?sslmode=require"
        )
        with self.assertRaises(NeonRuntimeRoleError):
            await self.provision(callbacks)
        sql = [call.args[0] for call in callbacks["execute_sql"].await_args_list]
        self.assertEqual(sql[-1], 'ALTER ROLE "grox_runtime_921" NOLOGIN')
        callbacks["verify_connection"].assert_not_awaited()
        callbacks["deliver_connection_uri"].assert_not_awaited()

    async def test_integer_role_existence_flag_is_rejected(self):
        callbacks = self.make_callbacks()
        callbacks["inspect_role"].return_value = {
            "exists": 1, "can_login": False, "superuser": False,
            "create_db": False, "create_role": False, "bypass_rls": False,
            "memberships": [],
        }
        with self.assertRaises(NeonRuntimeRoleError):
            await self.provision(callbacks)
        callbacks["execute_sql"].assert_not_awaited()
        callbacks["create_role"].assert_not_awaited()
        callbacks["reset_password"].assert_not_awaited()

    async def test_wrong_connection_identity_disables_login(self):
        callbacks = self.make_callbacks()
        callbacks["get_connection_uri"].return_value = (
            "postgresql://neondb_owner:secret@ep-example.neon.tech/neondb"
        )
        with self.assertRaises(NeonRuntimeRoleError):
            await self.provision(callbacks)
        sql = [call.args[0] for call in callbacks["execute_sql"].await_args_list]
        self.assertEqual(sql[-1], 'ALTER ROLE "grox_runtime_921" NOLOGIN')
        callbacks["verify_connection"].assert_not_awaited()
        callbacks["deliver_connection_uri"].assert_not_awaited()
