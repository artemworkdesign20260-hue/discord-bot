import unittest
import uuid
from unittest.mock import AsyncMock, patch

from neon_tenant_provisioner import (
    NeonProvisioningReconciliationRequired,
    NeonTenantProject,
    NeonTenantProjectProvisioner,
)
from neon_runtime_role_provisioner import NeonRuntimeRole
from tenant_provisioning_service import (
    provision_tenant_neon_project,
    provision_tenant_runtime_credentials,
)


ORDER_ID = 921
TENANT_NAME = "grox-order-921-abcdef012345"
ORG_ID = "org-test-123"
REGION_ID = "aws-us-east-2"


class AsyncContext:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, exc_type, exc, traceback):
        return False


class FakeConnection:
    def transaction(self):
        return AsyncContext(self)


class FakePool:
    def __init__(self):
        self.connection = FakeConnection()

    def acquire(self):
        return AsyncContext(self.connection)


class FakeOwnerSql:
    async def execute_sql(self, statement):
        return None

    async def create_runtime_role(self, role_name, temporary_password):
        return None

    async def inspect_role(self, *, role_name):
        return {"exists": False, "can_login": False, "superuser": False,
                "create_db": False, "create_role": False, "bypass_rls": False,
                "memberships": []}


def make_provisioner():
    return NeonTenantProjectProvisioner(
        api_key="test-key",
        org_id=ORG_ID,
        region_id=REGION_ID,
        request_json=AsyncMock(),
    )


class TenantProvisioningServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_runtime_credential_stage_uses_ledger_identity_and_fenced_operation_persistence(self):
        pool = FakePool()
        claim = {
            "lease_token": uuid.uuid4(), "attempt_count": 4,
            "neon_project_id": "project-921", "neon_branch_id": "br-main",
            "render_service_id": "srv-12345678",
        }
        operation_id = "12345678-1234-4234-8234-123456789abc"
        observed = {}
        caller_verify = AsyncMock(return_value=True)

        async def deliver(uri, *, service_id):
            observed["delivered_service_id"] = service_id
            return True

        async def fake_role_provisioner(**kwargs):
            observed.update(kwargs)
            self.assertTrue(await kwargs["mark_reset_intent"](
                project_id="project-921", branch_id="br-main",
                role_name="grox_runtime_921",
            ))
            self.assertTrue(await kwargs["persist_operation_ids"](
                project_id="project-921", branch_id="br-main",
                role_name="grox_runtime_921", operation_ids=(operation_id,),
            ))
            self.assertTrue(await kwargs["deliver_connection_uri"]("postgresql://secret"))
            self.assertTrue(await kwargs["verify_connection"]("postgresql://secret"))
            return NeonRuntimeRole(
                role_name="grox_runtime_921", branch_id="br-main",
                database_name="neondb",
            )

        with (
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"status": "project_created"})),
            patch("tenant_provisioning_service.claim_tenant_lease", new=AsyncMock(return_value=claim)),
            patch("tenant_provisioning_service.persist_tenant_credential_operation_ids", new=AsyncMock(return_value=True)) as persist_ops,
            patch("tenant_provisioning_service.mark_tenant_credential_reset_intent", new=AsyncMock(return_value=True)) as mark_reset_intent,
            patch("tenant_provisioning_service.mark_tenant_credential_ready", new=AsyncMock(return_value=True)) as mark_ready,
            patch("tenant_provisioning_service.release_tenant_lease", new=AsyncMock(return_value=True)) as release,
            patch("tenant_provisioning_service.provision_neon_runtime_role", new=AsyncMock(side_effect=fake_role_provisioner)),
            patch("tenant_provisioning_service.NeonOwnerSqlSession", return_value=AsyncContext(FakeOwnerSql())),
            patch("tenant_provisioning_service.verify_neon_runtime_connection", new=AsyncMock(return_value=True)) as verify_smoke,
        ):
            outcome = await provision_tenant_runtime_credentials(
                pool, order_id=ORDER_ID, tenant_project_name=TENANT_NAME,
                neon_org_id=ORG_ID, neon_region_id=REGION_ID,
                runtime_role_name="grox_runtime_921",
                runtime_role_kwargs={
                    "owner_connection_uri": "postgresql://neondb_owner:secret@ep-example.neon.tech/neondb?sslmode=require",
                    "owner_expected_hostname": "ep-example.neon.tech",
                    "database_name": "neondb", "schema_name": "public",
                    "database_owner_role": "neondb_owner",
                    "deliver_connection_uri": deliver,
                    "neon_api_key": "test-neon-key",
                    "neon_request_json": AsyncMock(return_value=(200, {})),
                    "verify_connection": caller_verify,
                },
            )
        self.assertEqual(outcome.status, "credential_ready")
        self.assertEqual(observed["project_id"], "project-921")
        self.assertEqual(observed["branch_id"], "br-main")
        self.assertEqual(observed["role_name"], "grox_runtime_921")
        self.assertEqual(observed["database_name"], "neondb")
        self.assertNotIn("owner_connection_uri", observed)
        self.assertNotIn("owner_expected_hostname", observed)
        self.assertTrue(callable(observed["execute_sql"]))
        self.assertTrue(callable(observed["create_role"]))
        self.assertTrue(callable(observed["inspect_role"]))
        self.assertTrue(callable(observed["reset_password"]))
        self.assertTrue(callable(observed["get_connection_uri"]))
        self.assertTrue(callable(observed["wait_for_operations"]))
        self.assertTrue(callable(observed["verify_connection"]))
        caller_verify.assert_not_awaited()
        verify_smoke.assert_awaited_once_with(
            "postgresql://secret", expected_hostname="ep-example.neon.tech",
            expected_role="grox_runtime_921", expected_database="neondb",
        )
        self.assertNotIn("neon_api_key", observed)
        self.assertNotIn("neon_request_json", observed)
        self.assertEqual(observed["delivered_service_id"], "srv-12345678")
        persist_ops.assert_awaited_once()
        mark_reset_intent.assert_awaited_once()
        mark_ready.assert_awaited_once()
        release.assert_not_awaited()

    async def test_runtime_credential_stage_refuses_missing_project_or_render_identity(self):
        pool = FakePool()
        claim = {"lease_token": uuid.uuid4(), "attempt_count": 2,
                 "neon_project_id": "project-921", "neon_branch_id": "br-main",
                 "render_service_id": None}
        with (
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"status": "project_created"})),
            patch("tenant_provisioning_service.claim_tenant_lease", new=AsyncMock(return_value=claim)),
            patch("tenant_provisioning_service.release_tenant_lease", new=AsyncMock(return_value=True)),
            patch("tenant_provisioning_service.provision_neon_runtime_role", new=AsyncMock()) as provision,
        ):
            outcome = await provision_tenant_runtime_credentials(
                pool, order_id=ORDER_ID, tenant_project_name=TENANT_NAME,
                neon_org_id=ORG_ID, neon_region_id=REGION_ID,
                runtime_role_name="grox_runtime_921",
                runtime_role_kwargs={},
            )
        self.assertEqual(outcome.status, "project_or_render_not_ready")
        provision.assert_not_awaited()

    async def test_runtime_credential_stage_is_idempotent_when_already_ready(self):
        pool = FakePool()
        with (
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={
                "status": "credential_ready", "runtime_role_name": "grox_runtime_921",
                "neon_branch_id": "br-main",
                "credential_reset_attempted_at": "2026-12-31T13:00:00Z",
            })),
            patch("tenant_provisioning_service.claim_tenant_lease", new=AsyncMock()) as claim,
            patch("tenant_provisioning_service.provision_neon_runtime_role", new=AsyncMock()) as provision,
        ):
            outcome = await provision_tenant_runtime_credentials(
                pool, order_id=ORDER_ID, tenant_project_name=TENANT_NAME,
                neon_org_id=ORG_ID, neon_region_id=REGION_ID,
                runtime_role_name="grox_runtime_921", runtime_role_kwargs={},
            )
        self.assertEqual(outcome.status, "credential_ready")
        claim.assert_not_awaited()
        provision.assert_not_awaited()

    async def test_ambiguous_runtime_password_reset_is_fenced_for_reconciliation(self):
        pool = FakePool()
        claim = {
            "lease_token": uuid.uuid4(), "attempt_count": 5,
            "neon_project_id": "project-921", "neon_branch_id": "br-main",
            "render_service_id": "srv-12345678",
        }
        async def fail_after_intent(**kwargs):
            self.assertTrue(await kwargs["mark_reset_intent"](
                project_id="project-921", branch_id="br-main",
                role_name="grox_runtime_921",
            ))
            raise NeonProvisioningReconciliationRequired("uncertain")

        with (
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"status": "project_created"})),
            patch("tenant_provisioning_service.claim_tenant_lease", new=AsyncMock(return_value=claim)),
            patch("tenant_provisioning_service.mark_tenant_credential_reset_intent", new=AsyncMock(return_value=True)) as mark_reset_intent,
            patch("tenant_provisioning_service.mark_tenant_reconciliation_required", new=AsyncMock(return_value=True)) as mark_reconcile,
            patch("tenant_provisioning_service.release_tenant_lease", new=AsyncMock(return_value=True)) as release,
            patch(
                "tenant_provisioning_service.provision_neon_runtime_role",
                new=AsyncMock(side_effect=fail_after_intent),
            ) as provision,
            patch("tenant_provisioning_service.NeonOwnerSqlSession", return_value=AsyncContext(FakeOwnerSql())),
        ):
            outcome = await provision_tenant_runtime_credentials(
                pool, order_id=ORDER_ID, tenant_project_name=TENANT_NAME,
                neon_org_id=ORG_ID, neon_region_id=REGION_ID,
                runtime_role_name="grox_runtime_921",
                runtime_role_kwargs={
                    "owner_connection_uri": "postgresql://neondb_owner:secret@ep-example.neon.tech/neondb?sslmode=require",
                    "owner_expected_hostname": "ep-example.neon.tech",
                    "database_name": "neondb", "schema_name": "public",
                    "database_owner_role": "neondb_owner",
                    "deliver_connection_uri": AsyncMock(return_value=True),
                    "neon_api_key": "test-neon-key",
                    "neon_request_json": AsyncMock(return_value=(200, {})),
                },
            )
        self.assertEqual(outcome.status, "needs_reconciliation")
        mark_reset_intent.assert_awaited_once()
        mark_reconcile.assert_awaited_once()
        self.assertEqual(mark_reconcile.await_args.kwargs["error_code"], "CREDENTIAL_RESET_OUTCOME_UNKNOWN")
        release.assert_awaited_once()
        provision.assert_awaited_once()

    async def test_credential_stage_does_not_retry_reconciliation_blocked_reset(self):
        pool = FakePool()
        with (
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={
                "status": "needs_reconciliation",
                "last_error_code": "CREDENTIAL_RESET_OUTCOME_UNKNOWN",
                "runtime_role_name": "grox_runtime_921",
                "neon_branch_id": "br-main",
            })),
            patch("tenant_provisioning_service.claim_tenant_lease", new=AsyncMock()) as claim,
            patch("tenant_provisioning_service.provision_neon_runtime_role", new=AsyncMock()) as provision,
        ):
            outcome = await provision_tenant_runtime_credentials(
                pool, order_id=ORDER_ID, tenant_project_name=TENANT_NAME,
                neon_org_id=ORG_ID, neon_region_id=REGION_ID,
                runtime_role_name="grox_runtime_921", runtime_role_kwargs={},
            )
        self.assertEqual(outcome.status, "needs_reconciliation")
        claim.assert_not_awaited()
        provision.assert_not_awaited()

    async def test_crashed_after_reset_intent_blocks_a_second_reset(self):
        pool = FakePool()
        claim = {
            "lease_token": uuid.uuid4(), "attempt_count": 6,
            "neon_project_id": "project-921", "neon_branch_id": "br-main",
            "render_service_id": "srv-12345678",
            "credential_reset_attempted_at": "2026-12-31T13:00:00Z",
        }
        with (
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"status": "project_created"})),
            patch("tenant_provisioning_service.claim_tenant_lease", new=AsyncMock(return_value=claim)),
            patch("tenant_provisioning_service.mark_tenant_reconciliation_required", new=AsyncMock(return_value=True)) as mark_reconcile,
            patch("tenant_provisioning_service.release_tenant_lease", new=AsyncMock(return_value=True)) as release,
            patch("tenant_provisioning_service.provision_neon_runtime_role", new=AsyncMock()) as provision,
        ):
            outcome = await provision_tenant_runtime_credentials(
                pool, order_id=ORDER_ID, tenant_project_name=TENANT_NAME,
                neon_org_id=ORG_ID, neon_region_id=REGION_ID,
                runtime_role_name="grox_runtime_921", runtime_role_kwargs={},
            )
        self.assertEqual(outcome.status, "needs_reconciliation")
        mark_reconcile.assert_awaited_once()
        self.assertEqual(mark_reconcile.await_args.kwargs["error_code"], "CREDENTIAL_RESET_INTENT_PENDING")
        release.assert_awaited_once()
        provision.assert_not_awaited()

    async def test_project_stage_marks_interrupted_credential_intent_for_reconciliation(self):
        pool = FakePool()
        provisioner = make_provisioner()
        provisioner.provision_project = AsyncMock()
        claim = {
            "lease_token": uuid.uuid4(), "attempt_count": 7,
            "neon_project_id": "project-921", "neon_branch_id": "br-main",
            "credential_reset_attempted_at": "2026-12-31T13:00:00Z",
        }
        with (
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"status": "project_created"})),
            patch("tenant_provisioning_service.claim_tenant_lease", new=AsyncMock(return_value=claim)),
            patch("tenant_provisioning_service.mark_tenant_reconciliation_required", new=AsyncMock(return_value=True)) as mark_reconcile,
            patch("tenant_provisioning_service.release_tenant_lease", new=AsyncMock(return_value=True)) as release,
        ):
            outcome = await provision_tenant_neon_project(
                pool, provisioner, order_id=ORDER_ID,
                tenant_project_name=TENANT_NAME,
                neon_org_id=ORG_ID, neon_region_id=REGION_ID,
            )
        self.assertEqual(outcome.status, "needs_reconciliation")
        mark_reconcile.assert_awaited_once()
        self.assertEqual(mark_reconcile.await_args.kwargs["error_code"], "CREDENTIAL_RESET_INTENT_PENDING")
        release.assert_awaited_once()
        provisioner.provision_project.assert_not_awaited()

    async def test_project_stage_preserves_credential_reconciliation_block(self):
        pool = FakePool()
        provisioner = make_provisioner()
        provisioner.provision_project = AsyncMock()
        with (
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={
                "status": "needs_reconciliation",
                "last_error_code": "CREDENTIAL_RESET_OUTCOME_UNKNOWN",
                "neon_project_id": "project-921",
                "neon_branch_id": "br-main",
            })),
            patch("tenant_provisioning_service.claim_tenant_lease", new=AsyncMock()) as claim,
        ):
            outcome = await provision_tenant_neon_project(
                pool, provisioner, order_id=ORDER_ID,
                tenant_project_name=TENANT_NAME,
                neon_org_id=ORG_ID, neon_region_id=REGION_ID,
            )
        self.assertEqual(outcome.status, "needs_reconciliation")
        self.assertEqual(outcome.project_id, "project-921")
        claim.assert_not_awaited()
        provisioner.provision_project.assert_not_awaited()

    async def test_service_records_intent_before_call_and_persists_project(self):
        pool = FakePool()
        provisioner = make_provisioner()
        async def fake_provision_project(**kwargs):
            self.assertTrue(kwargs["allow_create"])
            self.assertTrue(await kwargs["before_create"]())
            return NeonTenantProject(
                project_id="project-921",
                project_name=TENANT_NAME,
                org_id=ORG_ID,
                region_id=REGION_ID,
                branch_id="branch-main",
                operation_ids=("12345678-1234-4234-8234-123456789abc",),
                created=True,
            )

        provisioner.provision_project = AsyncMock(side_effect=fake_provision_project)
        claim = {
            "lease_token": uuid.uuid4(),
            "attempt_count": 1,
            "create_attempted_at": None,
        }
        with (
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"status": "requested"})),
            patch("tenant_provisioning_service.claim_tenant_lease", new=AsyncMock(return_value=claim)),
            patch("tenant_provisioning_service.mark_tenant_create_intent", new=AsyncMock(return_value=True)) as intent,
            patch("tenant_provisioning_service.mark_tenant_project_created", new=AsyncMock(return_value=True)) as persist,
            patch("tenant_provisioning_service.persist_tenant_operation_ids", new=AsyncMock(return_value=True)) as persist_ops,
            patch.object(provisioner, "wait_for_operations", new=AsyncMock()) as wait_ops,
            patch("tenant_provisioning_service.release_tenant_lease", new=AsyncMock(return_value=True)) as release,
        ):
            outcome = await provision_tenant_neon_project(
                pool,
                provisioner,
                order_id=ORDER_ID,
                tenant_project_name=TENANT_NAME,
                neon_org_id=ORG_ID,
                neon_region_id=REGION_ID,
            )
            self.assertEqual(intent.await_count, 1)
            self.assertEqual(outcome.status, "project_created")
            self.assertEqual(outcome.project_id, "project-921")
            self.assertTrue(outcome.created)
            persist.assert_awaited_once()
            persist_ops.assert_awaited_once()
            wait_ops.assert_awaited_once()
            release.assert_awaited_once()

    async def test_previous_create_intent_forces_read_only_reconciliation(self):
        pool = FakePool()
        provisioner = make_provisioner()
        provisioner.provision_project = AsyncMock(
            side_effect=NeonProvisioningReconciliationRequired("pending")
        )
        claim = {
            "lease_token": uuid.uuid4(),
            "attempt_count": 2,
            "create_attempted_at": object(),
        }
        with (
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"status": "requested"})),
            patch("tenant_provisioning_service.claim_tenant_lease", new=AsyncMock(return_value=claim)),
            patch("tenant_provisioning_service.mark_tenant_create_intent", new=AsyncMock()) as intent,
            patch("tenant_provisioning_service.mark_tenant_reconciliation_required", new=AsyncMock(return_value=True)) as reconcile,
            patch("tenant_provisioning_service.release_tenant_lease", new=AsyncMock(return_value=True)) as release,
        ):
            outcome = await provision_tenant_neon_project(
                pool,
                provisioner,
                order_id=ORDER_ID,
                tenant_project_name=TENANT_NAME,
                neon_org_id=ORG_ID,
                neon_region_id=REGION_ID,
            )
            kwargs = provisioner.provision_project.await_args.kwargs
            self.assertFalse(kwargs["allow_create"])
            self.assertIsNone(kwargs["before_create"])
            intent.assert_not_awaited()
            reconcile.assert_awaited_once()
            release.assert_awaited_once()
            self.assertEqual(outcome.status, "needs_reconciliation")

    async def test_ready_ledger_row_returns_idempotently_without_new_lease(self):
        pool = FakePool()
        provisioner = make_provisioner()
        provisioner.provision_project = AsyncMock()
        with (
            patch(
                "tenant_provisioning_service.ensure_tenant_record",
                new=AsyncMock(
                    return_value={
                        "status": "ready",
                        "neon_project_id": "project-921",
                        "neon_branch_id": "branch-main",
                    }
                ),
            ),
            patch("tenant_provisioning_service.claim_tenant_lease", new=AsyncMock()) as claim,
        ):
            outcome = await provision_tenant_neon_project(
                pool,
                provisioner,
                order_id=ORDER_ID,
                tenant_project_name=TENANT_NAME,
                neon_org_id=ORG_ID,
                neon_region_id=REGION_ID,
            )
        claim.assert_not_awaited()
        provisioner.provision_project.assert_not_awaited()
        self.assertEqual(outcome.status, "ready")
        self.assertEqual(outcome.project_id, "project-921")

    async def test_busy_lease_stops_before_provider_call(self):
        pool = FakePool()
        provisioner = make_provisioner()
        provisioner.provision_project = AsyncMock()
        with (
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"status": "requested"})),
            patch("tenant_provisioning_service.claim_tenant_lease", new=AsyncMock(return_value=None)),
        ):
            outcome = await provision_tenant_neon_project(
                pool,
                provisioner,
                order_id=ORDER_ID,
                tenant_project_name=TENANT_NAME,
                neon_org_id=ORG_ID,
                neon_region_id=REGION_ID,
            )
        provisioner.provision_project.assert_not_awaited()
        self.assertEqual(outcome.status, "busy")

    async def test_lost_lease_prevents_project_metadata_persistence(self):
        pool = FakePool()
        provisioner = make_provisioner()
        provisioner.provision_project = AsyncMock(
            return_value=NeonTenantProject(
                project_id="project-921",
                project_name=TENANT_NAME,
                org_id=ORG_ID,
                region_id=REGION_ID,
                branch_id=None,
                operation_ids=(),
                created=False,
            )
        )
        claim = {
            "lease_token": uuid.uuid4(),
            "attempt_count": 3,
            "create_attempted_at": object(),
        }
        with (
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"status": "requested"})),
            patch("tenant_provisioning_service.claim_tenant_lease", new=AsyncMock(return_value=claim)),
            patch("tenant_provisioning_service.mark_tenant_project_created", new=AsyncMock(return_value=False)) as persist,
            patch("tenant_provisioning_service.release_tenant_lease", new=AsyncMock(return_value=True)),
        ):
            outcome = await provision_tenant_neon_project(
                pool,
                provisioner,
                order_id=ORDER_ID,
                tenant_project_name=TENANT_NAME,
                neon_org_id=ORG_ID,
                neon_region_id=REGION_ID,
            )
        persist.assert_awaited_once()
        self.assertEqual(outcome.status, "lease_lost")


    async def test_service_persists_operation_ids_and_waits_before_project_created(self):
        pool = FakePool()
        provisioner = make_provisioner()
        operation_id = "12345678-1234-4234-8234-123456789abc"
        project = NeonTenantProject(
            project_id="project-921",
            project_name=TENANT_NAME,
            org_id=ORG_ID,
            region_id=REGION_ID,
            branch_id="branch-main",
            operation_ids=(operation_id,),
            created=True,
        )
        provisioner.provision_project = AsyncMock(return_value=project)
        provisioner.wait_for_operations = AsyncMock(return_value=("finished",))
        claim = {"lease_token": uuid.uuid4(), "attempt_count": 1,
                 "create_attempted_at": None, "neon_operation_ids": []}
        with (
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"status": "requested"})),
            patch("tenant_provisioning_service.claim_tenant_lease", new=AsyncMock(return_value=claim)),
            patch("tenant_provisioning_service.mark_tenant_create_intent", new=AsyncMock(return_value=True)),
            patch("tenant_provisioning_service.persist_tenant_operation_ids", new=AsyncMock(return_value=True)) as persist_ops,
            patch("tenant_provisioning_service.mark_tenant_project_created", new=AsyncMock(return_value=True)) as persist_project,
            patch("tenant_provisioning_service.release_tenant_lease", new=AsyncMock(return_value=True)),
        ):
            outcome = await provision_tenant_neon_project(
                pool, provisioner, order_id=ORDER_ID,
                tenant_project_name=TENANT_NAME, neon_org_id=ORG_ID,
                neon_region_id=REGION_ID,
            )
        persist_ops.assert_awaited_once()
        provisioner.wait_for_operations.assert_awaited_once_with(
            project_id="project-921", operation_ids=(operation_id,)
        )
        persist_project.assert_awaited_once()
        self.assertEqual(outcome.status, "project_created")

    async def test_service_resumes_waiting_on_persisted_operation_ids(self):
        pool = FakePool()
        provisioner = make_provisioner()
        operation_id = "12345678-1234-4234-8234-123456789abc"
        provisioner.provision_project = AsyncMock(return_value=NeonTenantProject(
            project_id="project-921", project_name=TENANT_NAME, org_id=ORG_ID,
            region_id=REGION_ID, branch_id="branch-main", operation_ids=(),
            created=False,
        ))
        provisioner.wait_for_operations = AsyncMock(return_value=("finished",))
        claim = {"lease_token": uuid.uuid4(), "attempt_count": 2,
                 "create_attempted_at": object(), "neon_operation_ids": [operation_id]}
        with (
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"status": "requested"})),
            patch("tenant_provisioning_service.claim_tenant_lease", new=AsyncMock(return_value=claim)),
            patch("tenant_provisioning_service.mark_tenant_project_created", new=AsyncMock(return_value=True)),
            patch("tenant_provisioning_service.persist_tenant_operation_ids", new=AsyncMock()) as persist_ops,
            patch("tenant_provisioning_service.release_tenant_lease", new=AsyncMock(return_value=True)),
        ):
            outcome = await provision_tenant_neon_project(
                pool, provisioner, order_id=ORDER_ID,
                tenant_project_name=TENANT_NAME, neon_org_id=ORG_ID,
                neon_region_id=REGION_ID,
            )
        persist_ops.assert_not_awaited()
        provisioner.wait_for_operations.assert_awaited_once_with(
            project_id="project-921", operation_ids=(operation_id,)
        )
        self.assertEqual(outcome.status, "project_created")


    async def test_service_decodes_asyncpg_jsonb_text_for_restart_recovery(self):
        pool = FakePool()
        provisioner = make_provisioner()
        operation_id = "12345678-1234-4234-8234-123456789abc"
        provisioner.provision_project = AsyncMock(return_value=NeonTenantProject(
            project_id="project-921", project_name=TENANT_NAME, org_id=ORG_ID,
            region_id=REGION_ID, branch_id="branch-main", operation_ids=(),
            created=False,
        ))
        provisioner.wait_for_operations = AsyncMock(return_value=("finished",))
        claim = {"lease_token": uuid.uuid4(), "attempt_count": 2,
                 "create_attempted_at": object(),
                 "neon_operation_ids": '["' + operation_id + '"]'}
        with (
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"status": "requested"})),
            patch("tenant_provisioning_service.claim_tenant_lease", new=AsyncMock(return_value=claim)),
            patch("tenant_provisioning_service.mark_tenant_project_created", new=AsyncMock(return_value=True)),
            patch("tenant_provisioning_service.release_tenant_lease", new=AsyncMock(return_value=True)),
        ):
            outcome = await provision_tenant_neon_project(
                pool, provisioner, order_id=ORDER_ID,
                tenant_project_name=TENANT_NAME, neon_org_id=ORG_ID,
                neon_region_id=REGION_ID,
            )
        provisioner.wait_for_operations.assert_awaited_once_with(
            project_id="project-921", operation_ids=(operation_id,)
        )
        self.assertEqual(outcome.status, "project_created")


if __name__ == "__main__":
    unittest.main()
