import json
import unittest
import uuid

from tenant_provisioning_ledger import (
    PROVISIONABLE_STATES,
    TenantLedgerError,
    claim_tenant_lease,
    ensure_tenant_record,
    mark_tenant_create_intent,
    mark_tenant_project_created,
    mark_tenant_credential_ready,
    mark_tenant_credential_reset_intent,
    mark_tenant_render_deploy_intent,
    persist_tenant_render_deploy_id,
    mark_tenant_ready,
    persist_tenant_render_service_id,
    persist_tenant_operation_ids,
    persist_tenant_credential_operation_ids,
    mark_tenant_reconciliation_required,
    release_tenant_lease,
    renew_tenant_lease,
)


ORDER_ID = 814
TENANT_NAME = "grox-order-814-abcdef012345"
ORG_ID = "org-test-123"
REGION_ID = "aws-us-east-2"


class FakeConnection:
    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.calls = []

    async def fetchrow(self, query, *args):
        self.calls.append((query, args))
        if self.rows:
            return self.rows.pop(0)
        return None


class TenantProvisioningLedgerTests(unittest.IsolatedAsyncioTestCase):
    async def test_ensure_record_inserts_identity_without_secret_fields(self):
        expected = {
            "order_id": ORDER_ID,
            "tenant_key": TENANT_NAME,
            "neon_project_name": TENANT_NAME,
            "neon_org_id": ORG_ID,
            "neon_region_id": REGION_ID,
            "status": "requested",
        }
        connection = FakeConnection([expected])
        result = await ensure_tenant_record(
            connection,
            order_id=ORDER_ID,
            tenant_project_name=TENANT_NAME,
            neon_org_id=ORG_ID,
            neon_region_id=REGION_ID,
        )
        self.assertEqual(result, expected)
        query, args = connection.calls[0]
        self.assertIn("ON CONFLICT (order_id) DO NOTHING", query)
        self.assertEqual(args, (ORDER_ID, TENANT_NAME, ORG_ID, REGION_ID))
        self.assertNotRegex(query.lower(), r"\b(password|api_key|connection_string|database_url)\b")

    async def test_ensure_record_reads_existing_row_and_rejects_identity_drift(self):
        stored = {
            "order_id": ORDER_ID,
            "tenant_key": TENANT_NAME,
            "neon_project_name": TENANT_NAME,
            "neon_org_id": "org-another",
            "neon_region_id": REGION_ID,
        }
        connection = FakeConnection([None, stored])
        with self.assertRaisesRegex(TenantLedgerError, "identity mismatch"):
            await ensure_tenant_record(
                connection,
                order_id=ORDER_ID,
                tenant_project_name=TENANT_NAME,
                neon_org_id=ORG_ID,
                neon_region_id=REGION_ID,
            )
        self.assertEqual(len(connection.calls), 2)
        self.assertIn("SELECT *", connection.calls[1][0])

    async def test_claim_uses_atomic_expiry_fence_and_bounded_lease(self):
        claimed = {"order_id": ORDER_ID, "lease_token": uuid.uuid4(), "attempt_count": 1}
        connection = FakeConnection([claimed])
        result = await claim_tenant_lease(connection, order_id=ORDER_ID, lease_seconds=180)
        self.assertEqual(result, claimed)
        query, args = connection.calls[0]
        self.assertIn("lease_expires_at <= clock_timestamp()", query)
        self.assertIn("lease_token IS NULL", query)
        self.assertIn("attempt_count = attempt_count + 1", query)
        self.assertEqual(args[0], ORDER_ID)
        self.assertIsInstance(args[1], uuid.UUID)
        self.assertEqual(args[2], 180)
        self.assertEqual(args[3], list(PROVISIONABLE_STATES))

    async def test_claim_returns_none_when_another_worker_owns_lease(self):
        connection = FakeConnection([None])
        result = await claim_tenant_lease(connection, order_id=ORDER_ID)
        self.assertIsNone(result)
        query = connection.calls[0][0]
        self.assertIn("lease_token IS NULL OR lease_expires_at <= clock_timestamp()", query)

    async def test_claim_rejects_unbounded_lease_duration(self):
        connection = FakeConnection()
        for value in (True, 29, 901, 1.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                await claim_tenant_lease(
                    connection, order_id=ORDER_ID, lease_seconds=value
                )
        self.assertEqual(connection.calls, [])

    async def test_create_intent_is_single_use_and_persisted_before_post(self):
        connection = FakeConnection([{"order_id": ORDER_ID}])
        token = uuid.uuid4()
        self.assertTrue(
            await mark_tenant_create_intent(
                connection, order_id=ORDER_ID, lease_token=token
            )
        )
        query, args = connection.calls[0]
        self.assertIn("status = 'creating'", query)
        self.assertIn("create_attempted_at = clock_timestamp()", query)
        self.assertIn("status = ANY($3::text[])", query)
        self.assertIn("create_attempted_at IS NULL", query)
        self.assertEqual(args[2], ["requested", "needs_reconciliation", "retryable_error"])
        self.assertIn("lease_expires_at > clock_timestamp()", query)
        self.assertEqual(args, (ORDER_ID, token, ["requested", "needs_reconciliation", "retryable_error"]))

    async def test_second_create_intent_is_rejected_by_conditional_update(self):
        connection = FakeConnection([None])
        self.assertFalse(
            await mark_tenant_create_intent(
                connection, order_id=ORDER_ID, lease_token=uuid.uuid4()
            )
        )

    async def test_project_result_is_fenced_by_live_lease(self):
        connection = FakeConnection([{"order_id": ORDER_ID}])
        token = uuid.uuid4()
        self.assertTrue(
            await mark_tenant_project_created(
                connection,
                order_id=ORDER_ID,
                lease_token=token,
                project_id="project-814",
                branch_id="branch-main",
            )
        )
        query, args = connection.calls[0]
        self.assertIn("lease_token = $2", query)
        self.assertIn("lease_expires_at > clock_timestamp()", query)
        self.assertIn("status = ANY($5::text[])", query)
        self.assertEqual(args[0:4], (ORDER_ID, token, "project-814", "branch-main"))

    async def test_project_persistence_refuses_to_overwrite_another_project_identity(self):
        connection = FakeConnection([None])
        self.assertFalse(
            await mark_tenant_project_created(
                connection,
                order_id=ORDER_ID,
                lease_token=uuid.uuid4(),
                project_id="different-project-id",
                branch_id="different-branch",
            )
        )
        query = connection.calls[0][0]
        self.assertIn("neon_project_id IS NULL OR neon_project_id = $3", query)
        self.assertIn("neon_branch_id IS NULL", query)

    async def test_stale_worker_cannot_persist_project_result(self):
        connection = FakeConnection([None])
        self.assertFalse(
            await mark_tenant_project_created(
                connection,
                order_id=ORDER_ID,
                lease_token=uuid.uuid4(),
                project_id="project-814",
                branch_id=None,
            )
        )

    async def test_reconciliation_state_is_persisted_with_safe_error_code(self):
        connection = FakeConnection([{"order_id": ORDER_ID}])
        token = uuid.uuid4()
        self.assertTrue(
            await mark_tenant_reconciliation_required(
                connection,
                order_id=ORDER_ID,
                lease_token=token,
                error_code="NEON_TIMEOUT",
            )
        )
        query, args = connection.calls[0]
        self.assertIn("status = 'needs_reconciliation'", query)
        self.assertIn("lease_token = $2", query)
        self.assertEqual(args[2], "NEON_TIMEOUT")
        with self.assertRaises(ValueError):
            await mark_tenant_reconciliation_required(
                connection,
                order_id=ORDER_ID,
                lease_token=token,
                error_code="password=secret",
            )

    async def test_renew_and_release_require_exact_lease_token(self):
        token = uuid.uuid4()
        connection = FakeConnection([{"order_id": ORDER_ID}, {"order_id": ORDER_ID}])
        self.assertTrue(
            await renew_tenant_lease(
                connection, order_id=ORDER_ID, lease_token=token, lease_seconds=240
            )
        )
        self.assertTrue(
            await release_tenant_lease(
                connection, order_id=ORDER_ID, lease_token=token
            )
        )
        renew_query, renew_args = connection.calls[0]
        release_query, release_args = connection.calls[1]
        self.assertIn("lease_token = $2", renew_query)
        self.assertIn("lease_expires_at > clock_timestamp()", renew_query)
        self.assertIn("lease_token = $2", release_query)
        self.assertEqual(renew_args[1], token)
        self.assertEqual(release_args, (ORDER_ID, token))

    async def test_invalid_identity_and_lease_tokens_fail_before_database_calls(self):
        connection = FakeConnection()
        with self.assertRaises(ValueError):
            await ensure_tenant_record(
                connection,
                order_id=ORDER_ID,
                tenant_project_name="wrong-order-name",
                neon_org_id=ORG_ID,
                neon_region_id=REGION_ID,
            )
        with self.assertRaises(ValueError):
            await mark_tenant_create_intent(
                connection, order_id=ORDER_ID, lease_token="not-a-uuid"
            )
        self.assertEqual(connection.calls, [])


    async def test_render_service_id_is_bound_once_under_live_lease(self):
        token = uuid.uuid4()
        connection = FakeConnection([{"order_id": ORDER_ID}])
        self.assertTrue(await persist_tenant_render_service_id(
            connection, order_id=ORDER_ID, lease_token=token,
            service_id="srv-12345678",
        ))
        query, args = connection.calls[0]
        self.assertIn("render_service_id = $3", query)
        self.assertIn("lease_token = $2", query)
        self.assertIn("lease_expires_at > clock_timestamp()", query)
        self.assertIn("render_service_id IS NULL OR render_service_id = $3", query)
        self.assertEqual(args, (ORDER_ID, token, "srv-12345678"))

    async def test_invalid_render_service_id_is_rejected_before_database_call(self):
        connection = FakeConnection()
        with self.assertRaises(ValueError):
            await persist_tenant_render_service_id(
                connection, order_id=ORDER_ID, lease_token=uuid.uuid4(),
                service_id="not-a-render-id",
            )
        self.assertEqual(connection.calls, [])

    async def test_credential_ready_requires_persisted_operations_and_live_lease(self):
        token = uuid.uuid4()
        connection = FakeConnection([{"order_id": ORDER_ID}])
        self.assertTrue(await mark_tenant_credential_ready(
            connection, order_id=ORDER_ID, lease_token=token,
            runtime_role_name="grox_runtime_814",
        ))
        query, args = connection.calls[0]
        self.assertIn("status = 'credential_ready'", query)
        self.assertIn("credential_operation_ids <> '[]'::jsonb", query)
        self.assertIn("render_service_id IS NOT NULL", query)
        self.assertIn("lease_expires_at > clock_timestamp()", query)
        self.assertIn("lease_token = NULL", query)
        self.assertIn("lease_expires_at = NULL", query)
        self.assertIn("credential_ready_at = clock_timestamp()", query)
        self.assertEqual(args, (ORDER_ID, token, "grox_runtime_814"))

    async def test_credential_ready_rejects_invalid_role_name_before_database_call(self):
        connection = FakeConnection()
        with self.assertRaises(ValueError):
            await mark_tenant_credential_ready(
                connection, order_id=ORDER_ID, lease_token=uuid.uuid4(),
                runtime_role_name='x"; DROP ROLE neondb_owner;--',
            )
        self.assertEqual(connection.calls, [])

    async def test_operation_ids_are_validated_persisted_and_lease_fenced(self):
        token = uuid.uuid4()
        operation_id = "12345678-1234-4234-8234-123456789abc"
        connection = FakeConnection([{"order_id": ORDER_ID}])
        self.assertTrue(await persist_tenant_operation_ids(
            connection, order_id=ORDER_ID, lease_token=token,
            operation_ids=[operation_id, operation_id],
        ))
        query, args = connection.calls[0]
        self.assertIn("neon_operation_ids = $3::jsonb", query)
        self.assertIn("lease_expires_at > clock_timestamp()", query)
        self.assertEqual(args[0:2], (ORDER_ID, token))
        self.assertEqual(args[2], '["' + operation_id + '"]')

    async def test_credential_operation_ids_are_separately_persisted_and_fenced(self):
        token = uuid.uuid4()
        operation_id = "12345678-1234-4234-8234-123456789abc"
        connection = FakeConnection([{"order_id": ORDER_ID}])
        self.assertTrue(await persist_tenant_credential_operation_ids(
            connection, order_id=ORDER_ID, lease_token=token,
            operation_ids=[operation_id, operation_id],
        ))
        query, args = connection.calls[0]
        self.assertIn("credential_operation_ids || $3::jsonb", query)
        self.assertIn("SELECT DISTINCT value", query)
        self.assertIn("jsonb_agg(value ORDER BY value)", query)
        self.assertIn("COUNT(DISTINCT value)", query)
        self.assertIn("<= 20", query)
        self.assertIn("lease_token = $2", query)
        self.assertIn("lease_expires_at > clock_timestamp()", query)
        self.assertEqual(args[2], '["' + operation_id + '"]')

    async def test_credential_operation_ids_append_without_overwriting_history(self):
        token = uuid.uuid4()
        first_id = "12345678-1234-4234-8234-123456789abc"
        second_id = "22345678-1234-4234-8234-123456789abc"
        connection = FakeConnection([{"order_id": ORDER_ID}])
        self.assertTrue(await persist_tenant_credential_operation_ids(
            connection, order_id=ORDER_ID, lease_token=token,
            operation_ids=[second_id, first_id, second_id],
        ))
        query, args = connection.calls[0]
        self.assertIn("credential_operation_ids || $3::jsonb", query)
        self.assertIn("SELECT DISTINCT value", query)
        self.assertIn("COUNT(DISTINCT value)", query)
        self.assertIn("<= 20", query)
        self.assertEqual(json.loads(args[2]), [second_id, first_id])

    async def test_credential_operation_ids_are_bounded_and_stale_lease_is_rejected(self):
        connection = FakeConnection([None])
        ids = [
            f"{index:08x}-1234-4234-8234-123456789abc"
            for index in range(1, 21)
        ]
        self.assertFalse(await persist_tenant_credential_operation_ids(
            connection, order_id=ORDER_ID, lease_token=uuid.uuid4(),
            operation_ids=ids,
        ))
        query, _ = connection.calls[0]
        self.assertIn("lease_expires_at > clock_timestamp()", query)
        self.assertIn("<= 20", query)
        with self.assertRaises(ValueError):
            await persist_tenant_credential_operation_ids(
                FakeConnection(), order_id=ORDER_ID, lease_token=uuid.uuid4(),
                operation_ids=ids + ["32345678-1234-4234-8234-123456789abc"],
            )

    async def test_credential_operation_ids_reject_invalid_ids(self):
        connection = FakeConnection()
        with self.assertRaises(ValueError):
            await persist_tenant_credential_operation_ids(
                connection, order_id=ORDER_ID, lease_token=uuid.uuid4(),
                operation_ids=["invalid"],
            )
        self.assertEqual(connection.calls, [])

    async def test_operation_ids_reject_invalid_values_without_database_call(self):
        connection = FakeConnection()
        with self.assertRaises(ValueError):
            await persist_tenant_operation_ids(
                connection, order_id=ORDER_ID, lease_token=uuid.uuid4(),
                operation_ids=["invalid"],
            )
        self.assertEqual(connection.calls, [])

    async def test_credential_reset_intent_is_live_lease_fenced_and_single_use(self):
        token = uuid.uuid4()
        connection = FakeConnection([{"order_id": ORDER_ID}])
        self.assertTrue(await mark_tenant_credential_reset_intent(
            connection, order_id=ORDER_ID, lease_token=token
        ))
        query, args = connection.calls[0]
        self.assertIn("credential_reset_attempted_at = clock_timestamp()", query)
        self.assertIn("status = 'project_created'", query)
        self.assertIn("credential_reset_attempted_at IS NULL", query)
        self.assertIn("lease_expires_at > clock_timestamp()", query)
        self.assertEqual(args, (ORDER_ID, token))

    async def test_reconciliation_can_fence_uncertain_credential_stage(self):
        token = uuid.uuid4()
        connection = FakeConnection([{"order_id": ORDER_ID}])
        self.assertTrue(await mark_tenant_reconciliation_required(
            connection,
            order_id=ORDER_ID,
            lease_token=token,
            error_code="CREDENTIAL_RESET_OUTCOME_UNKNOWN",
        ))
        query, args = connection.calls[0]
        self.assertIn("status = 'needs_reconciliation'", query)
        self.assertIn("lease_token = $2", query)
        self.assertIn("lease_expires_at > clock_timestamp()", query)
        self.assertIn("project_created", args[3])
        self.assertEqual(args[2], "CREDENTIAL_RESET_OUTCOME_UNKNOWN")


    async def test_render_deploy_intent_is_single_use_and_lease_fenced(self):
        token = uuid.uuid4()
        connection = FakeConnection([{"order_id": ORDER_ID}])
        self.assertTrue(await mark_tenant_render_deploy_intent(
            connection, order_id=ORDER_ID, lease_token=token,
            commit_sha="a" * 40,
        ))
        query, args = connection.calls[0]
        self.assertIn("render_deploy_attempted_at = clock_timestamp()", query)
        self.assertIn("render_deploy_intended_commit_sha = $3", query)
        self.assertIn("render_deploy_intended_commit_sha IS NULL", query)
        self.assertIn("status = 'credential_ready'", query)
        self.assertIn("render_service_id IS NOT NULL", query)
        self.assertIn("render_deploy_attempted_at IS NULL", query)
        self.assertIn("lease_expires_at > clock_timestamp()", query)
        self.assertEqual(args, (ORDER_ID, token, "a" * 40))

    async def test_render_deploy_intent_rejects_invalid_commit_before_database(self):
        connection = FakeConnection()
        with self.assertRaises(ValueError):
            await mark_tenant_render_deploy_intent(
                connection, order_id=ORDER_ID, lease_token=uuid.uuid4(),
                commit_sha="main",
            )
        self.assertEqual(connection.calls, [])

    async def test_render_deploy_id_binds_exact_service_and_commit(self):
        token = uuid.uuid4()
        commit = "a" * 40
        connection = FakeConnection([{"order_id": ORDER_ID}])
        self.assertTrue(await persist_tenant_render_deploy_id(
            connection, order_id=ORDER_ID, lease_token=token,
            service_id="srv-12345678", deploy_id="dep-12345678",
            commit_sha=commit,
        ))
        query, args = connection.calls[0]
        self.assertIn("render_service_id = $3", query)
        self.assertIn("render_deploy_attempted_at IS NOT NULL", query)
        self.assertIn("render_deploy_intended_commit_sha = $5", query)
        self.assertIn("render_deploy_id IS NULL OR render_deploy_id = $4", query)
        self.assertIn("render_deploy_commit_sha IS NULL OR render_deploy_commit_sha = $5", query)
        self.assertEqual(args, (ORDER_ID, token, "srv-12345678", "dep-12345678", commit))

    async def test_render_deploy_identity_rejects_invalid_values_before_database(self):
        connection = FakeConnection()
        with self.assertRaises(ValueError):
            await persist_tenant_render_deploy_id(
                connection, order_id=ORDER_ID, lease_token=uuid.uuid4(),
                service_id="srv-12345678", deploy_id="wrong",
                commit_sha="a" * 40,
            )
        with self.assertRaises(ValueError):
            await persist_tenant_render_deploy_id(
                connection, order_id=ORDER_ID, lease_token=uuid.uuid4(),
                service_id="srv-12345678", deploy_id="dep-12345678",
                commit_sha="main",
            )
        self.assertEqual(connection.calls, [])

    async def test_ready_requires_exact_persisted_deploy_and_live_lease(self):
        token = uuid.uuid4()
        commit = "b" * 40
        connection = FakeConnection([{"order_id": ORDER_ID}])
        self.assertTrue(await mark_tenant_ready(
            connection, order_id=ORDER_ID, lease_token=token,
            service_id="srv-12345678", deploy_id="dep-12345678",
            commit_sha=commit,
        ))
        query, args = connection.calls[0]
        self.assertIn("status = 'ready'", query)
        self.assertIn("render_service_id = $3", query)
        self.assertIn("render_deploy_id = $4", query)
        self.assertIn("render_deploy_commit_sha = $5", query)
        self.assertIn("render_deploy_intended_commit_sha = $5", query)
        self.assertIn("render_deploy_attempted_at IS NOT NULL", query)
        self.assertIn("render_deployed_at = clock_timestamp()", query)
        self.assertIn("ready_at = clock_timestamp()", query)
        self.assertIn("lease_token = NULL", query)
        self.assertIn("lease_expires_at > clock_timestamp()", query)
        self.assertEqual(args, (ORDER_ID, token, "srv-12345678", "dep-12345678", commit))

    async def test_ready_rejects_invalid_deploy_identity_before_database(self):
        connection = FakeConnection()
        with self.assertRaises(ValueError):
            await mark_tenant_ready(
                connection, order_id=ORDER_ID, lease_token=uuid.uuid4(),
                service_id="srv-12345678", deploy_id="dep-12345678",
                commit_sha="not-a-full-sha",
            )
        self.assertEqual(connection.calls, [])

if __name__ == "__main__":
    unittest.main()
