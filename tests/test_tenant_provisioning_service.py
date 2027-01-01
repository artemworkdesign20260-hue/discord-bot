import unittest
import uuid
from unittest.mock import ANY, AsyncMock, patch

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

        async def deliver(uri, *, service_id):
            observed["delivered_service_id"] = service_id
            return True

        async def fake_role_provisioner(**kwargs):
            observed.update(kwargs)
            self.assertTrue(await kwargs["ensure_live_lease"]())
            self.assertTrue(await kwargs["mark_reset_intent"](
                project_id="project-921", branch_id="br-main",
                role_name="grox_runtime_921",
            ))
            self.assertTrue(await kwargs["persist_operation_ids"](
                project_id="project-921", branch_id="br-main",
                role_name="grox_runtime_921", operation_ids=(operation_id,),
            ))
            self.assertTrue(await kwargs["deliver_connection_uri"]("postgresql://secret"))
            return NeonRuntimeRole(
                role_name="grox_runtime_921", branch_id="br-main",
                database_name="neondb",
            )

        with (
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"status": "project_created"})),
            patch("tenant_provisioning_service.claim_tenant_lease", new=AsyncMock(return_value=claim)),
            patch("tenant_provisioning_service.persist_tenant_credential_operation_ids", new=AsyncMock(return_value=True)) as persist_ops,
            patch("tenant_provisioning_service.mark_tenant_credential_reset_intent", new=AsyncMock(return_value=True)) as reset_intent,
            patch("tenant_provisioning_service.mark_tenant_credential_ready", new=AsyncMock(return_value=True)) as mark_ready,
            patch("tenant_provisioning_service.renew_tenant_lease", new=AsyncMock(return_value=True)) as renew,
            patch("tenant_provisioning_service.release_tenant_lease", new=AsyncMock(return_value=True)) as release,
            patch("tenant_provisioning_service.provision_neon_runtime_role", new=AsyncMock(side_effect=fake_role_provisioner)),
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
                    "deliver_connection_uri": deliver,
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
        self.assertEqual(observed["delivered_service_id"], "srv-12345678")
        reset_intent.assert_awaited_once()
        persist_ops.assert_awaited_once()
        mark_ready.assert_awaited_once()
        self.assertEqual(renew.await_count, 2)
        release.assert_not_awaited()

    async def test_render_delivery_is_not_ready_until_ledger_transition_succeeds(self):
        pool = FakePool()
        claim = {
            "lease_token": uuid.uuid4(), "attempt_count": 9,
            "neon_project_id": "project-921", "neon_branch_id": "br-main",
            "render_service_id": "srv-12345678",
        }
        delivered = []

        async def deliver(uri, *, service_id):
            delivered.append((uri, service_id))
            return True

        async def fake_role_provisioner(**kwargs):
            self.assertTrue(await kwargs["deliver_connection_uri"](
                "postgresql://secret"
            ))
            return NeonRuntimeRole(
                role_name="grox_runtime_921", branch_id="br-main",
                database_name="neondb",
            )

        with (
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"status": "project_created"})),
            patch("tenant_provisioning_service.claim_tenant_lease", new=AsyncMock(return_value=claim)),
            patch("tenant_provisioning_service.mark_tenant_credential_ready", new=AsyncMock(return_value=False)) as mark_ready,
            patch("tenant_provisioning_service.renew_tenant_lease", new=AsyncMock(return_value=True)),
            patch("tenant_provisioning_service.release_tenant_lease", new=AsyncMock(return_value=True)) as release,
            patch("tenant_provisioning_service.provision_neon_runtime_role", new=AsyncMock(side_effect=fake_role_provisioner)),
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
                    "deliver_connection_uri": deliver,
                },
            )
        self.assertEqual(delivered, [("postgresql://secret", "srv-12345678")])
        self.assertEqual(outcome.status, "lease_lost")
        mark_ready.assert_awaited_once()
        release.assert_awaited_once()

    async def test_runtime_credential_stage_reconciles_existing_reset_intent_without_provider_call(self):
        pool = FakePool()
        claim = {
            "lease_token": uuid.uuid4(), "attempt_count": 5,
            "neon_project_id": "project-921", "neon_branch_id": "br-main",
            "render_service_id": "srv-12345678",
            "credential_reset_attempted_at": object(),
            "credential_operation_ids": [],
        }
        with (
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"status": "project_created"})),
            patch("tenant_provisioning_service.claim_tenant_lease", new=AsyncMock(return_value=claim)),
            patch("tenant_provisioning_service.mark_tenant_reconciliation_required", new=AsyncMock(return_value=True)) as reconcile,
            patch("tenant_provisioning_service.release_tenant_lease", new=AsyncMock(return_value=True)) as release,
            patch("tenant_provisioning_service.provision_neon_runtime_role", new=AsyncMock()) as provision,
        ):
            outcome = await provision_tenant_runtime_credentials(
                pool, order_id=ORDER_ID, tenant_project_name=TENANT_NAME,
                neon_org_id=ORG_ID, neon_region_id=REGION_ID,
                runtime_role_name="grox_runtime_921", runtime_role_kwargs={},
            )
        self.assertEqual(outcome.status, "needs_reconciliation")
        reconcile.assert_awaited_once()
        release.assert_awaited_once()
        provision.assert_not_awaited()

    async def test_runtime_credential_stage_resumes_persisted_reset_operations(self):
        pool = FakePool()
        operation_id = "12345678-1234-4234-8234-123456789abc"
        claim = {
            "lease_token": uuid.uuid4(), "attempt_count": 6,
            "neon_project_id": "project-921", "neon_branch_id": "br-main",
            "render_service_id": "srv-12345678",
            "credential_reset_attempted_at": object(),
            "credential_operation_ids": [operation_id],
        }
        observed = {}
        async def fake_role(**kwargs):
            observed.update(kwargs)
            return NeonRuntimeRole(role_name="grox_runtime_921", branch_id="br-main", database_name="neondb")
        with (
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"status": "project_created"})),
            patch("tenant_provisioning_service.claim_tenant_lease", new=AsyncMock(return_value=claim)),
            patch("tenant_provisioning_service.mark_tenant_credential_ready", new=AsyncMock(return_value=True)),
            patch("tenant_provisioning_service.renew_tenant_lease", new=AsyncMock(return_value=True)) as renew,
            patch("tenant_provisioning_service.provision_neon_runtime_role", new=AsyncMock(side_effect=fake_role)) as provision,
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
                },
            )
        self.assertEqual(outcome.status, "credential_ready")
        self.assertEqual(observed["resume_operation_ids"], (operation_id,))
        renew.assert_awaited_once()
        provision.assert_awaited_once()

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
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"order_id": ORDER_ID, "tenant_key": TENANT_NAME, "neon_project_name": TENANT_NAME, "neon_org_id": ORG_ID, "neon_region_id": REGION_ID, "status": "project_created"})),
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
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"order_id": ORDER_ID, "tenant_key": TENANT_NAME, "neon_project_name": TENANT_NAME, "neon_org_id": ORG_ID, "neon_region_id": REGION_ID, "status": "project_created"})),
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
            self.assertTrue(callable(kwargs["ensure_live_lease"]))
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
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"order_id": ORDER_ID, "tenant_key": TENANT_NAME, "neon_project_name": TENANT_NAME, "neon_org_id": ORG_ID, "neon_region_id": REGION_ID, "status": "project_created"})),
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
                branch_id="branch-main",
                operation_ids=("12345678-1234-4234-8234-123456789abc",),
                created=False,
            )
        )
        claim = {
            "lease_token": uuid.uuid4(),
            "attempt_count": 3,
            "create_attempted_at": object(),
        }
        with (
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"order_id": ORDER_ID, "tenant_key": TENANT_NAME, "neon_project_name": TENANT_NAME, "neon_org_id": ORG_ID, "neon_region_id": REGION_ID, "status": "project_created"})),
            patch("tenant_provisioning_service.claim_tenant_lease", new=AsyncMock(return_value=claim)),
            patch("tenant_provisioning_service.persist_tenant_operation_ids", new=AsyncMock(return_value=True)),
            patch.object(provisioner, "wait_for_operations", new=AsyncMock(return_value=("finished",))),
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


    async def test_project_found_after_create_intent_without_operation_ids_requires_reconciliation(self):
        pool = FakePool()
        provisioner = make_provisioner()
        provisioner.provision_project = AsyncMock(return_value=NeonTenantProject(
            project_id="project-921", project_name=TENANT_NAME, org_id=ORG_ID,
            region_id=REGION_ID, branch_id="branch-main", operation_ids=(),
            created=False,
        ))
        claim = {
            "lease_token": uuid.uuid4(),
            "attempt_count": 4,
            "create_attempted_at": object(),
            "neon_operation_ids": [],
        }
        with (
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"order_id": ORDER_ID, "tenant_key": TENANT_NAME, "neon_project_name": TENANT_NAME, "neon_org_id": ORG_ID, "neon_region_id": REGION_ID, "status": "project_created"})),
            patch("tenant_provisioning_service.claim_tenant_lease", new=AsyncMock(return_value=claim)),
            patch("tenant_provisioning_service.mark_tenant_reconciliation_required", new=AsyncMock(return_value=True)) as reconcile,
            patch("tenant_provisioning_service.mark_tenant_project_created", new=AsyncMock()) as persist_project,
            patch("tenant_provisioning_service.persist_tenant_operation_ids", new=AsyncMock()) as persist_ops,
            patch("tenant_provisioning_service.release_tenant_lease", new=AsyncMock(return_value=True)) as release,
            patch.object(provisioner, "wait_for_operations", new=AsyncMock()) as wait_ops,
        ):
            outcome = await provision_tenant_neon_project(
                pool, provisioner, order_id=ORDER_ID,
                tenant_project_name=TENANT_NAME, neon_org_id=ORG_ID,
                neon_region_id=REGION_ID,
            )
        self.assertEqual(outcome.status, "needs_reconciliation")
        reconcile.assert_awaited_once()
        persist_project.assert_not_awaited()
        persist_ops.assert_not_awaited()
        wait_ops.assert_not_awaited()
        release.assert_awaited_once()

    async def test_newly_created_project_without_operation_ids_requires_reconciliation(self):
        pool = FakePool()
        provisioner = make_provisioner()
        provisioner.provision_project = AsyncMock(return_value=NeonTenantProject(
            project_id="project-921", project_name=TENANT_NAME, org_id=ORG_ID,
            region_id=REGION_ID, branch_id="branch-main", operation_ids=(),
            created=True,
        ))
        claim = {
            "lease_token": uuid.uuid4(),
            "attempt_count": 1,
            "create_attempted_at": None,
            "neon_operation_ids": [],
        }
        with (
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"order_id": ORDER_ID, "tenant_key": TENANT_NAME, "neon_project_name": TENANT_NAME, "neon_org_id": ORG_ID, "neon_region_id": REGION_ID, "status": "project_created"})),
            patch("tenant_provisioning_service.claim_tenant_lease", new=AsyncMock(return_value=claim)),
            patch("tenant_provisioning_service.mark_tenant_create_intent", new=AsyncMock(return_value=True)),
            patch("tenant_provisioning_service.mark_tenant_reconciliation_required", new=AsyncMock(return_value=True)) as reconcile,
            patch("tenant_provisioning_service.mark_tenant_project_created", new=AsyncMock()) as persist_project,
            patch("tenant_provisioning_service.release_tenant_lease", new=AsyncMock(return_value=True)) as release,
        ):
            outcome = await provision_tenant_neon_project(
                pool, provisioner, order_id=ORDER_ID,
                tenant_project_name=TENANT_NAME, neon_org_id=ORG_ID,
                neon_region_id=REGION_ID,
            )
        self.assertEqual(outcome.status, "needs_reconciliation")
        reconcile.assert_awaited_once()
        persist_project.assert_not_awaited()
        release.assert_awaited_once()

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
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"order_id": ORDER_ID, "tenant_key": TENANT_NAME, "neon_project_name": TENANT_NAME, "neon_org_id": ORG_ID, "neon_region_id": REGION_ID, "status": "project_created"})),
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
            project_id="project-921", operation_ids=(operation_id,),
            ensure_live_lease=ANY,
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
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"order_id": ORDER_ID, "tenant_key": TENANT_NAME, "neon_project_name": TENANT_NAME, "neon_org_id": ORG_ID, "neon_region_id": REGION_ID, "status": "project_created"})),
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
            project_id="project-921", operation_ids=(operation_id,),
            ensure_live_lease=ANY,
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
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"order_id": ORDER_ID, "tenant_key": TENANT_NAME, "neon_project_name": TENANT_NAME, "neon_org_id": ORG_ID, "neon_region_id": REGION_ID, "status": "project_created"})),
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
            project_id="project-921", operation_ids=(operation_id,),
            ensure_live_lease=ANY,
        )
        self.assertEqual(outcome.status, "project_created")


    async def test_malformed_credential_operation_ids_are_quarantined_and_lease_released(self):
        pool = FakePool()
        claim = {
            "lease_token": uuid.uuid4(), "attempt_count": 7,
            "neon_project_id": "project-921", "neon_branch_id": "br-main",
            "render_service_id": "srv-12345678",
            "credential_reset_attempted_at": object(),
            "credential_operation_ids": [{"unexpected": "object"}],
        }
        with (
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"status": "project_created"})),
            patch("tenant_provisioning_service.claim_tenant_lease", new=AsyncMock(return_value=claim)),
            patch("tenant_provisioning_service.mark_tenant_reconciliation_required", new=AsyncMock(return_value=True)) as reconcile,
            patch("tenant_provisioning_service.release_tenant_lease", new=AsyncMock(return_value=True)) as release,
            patch("tenant_provisioning_service.provision_neon_runtime_role", new=AsyncMock()) as provision,
        ):
            outcome = await provision_tenant_runtime_credentials(
                pool, order_id=ORDER_ID, tenant_project_name=TENANT_NAME,
                neon_org_id=ORG_ID, neon_region_id=REGION_ID,
                runtime_role_name="grox_runtime_921", runtime_role_kwargs={},
            )
        self.assertEqual(outcome.status, "needs_reconciliation")
        reconcile.assert_awaited_once()
        self.assertEqual(reconcile.await_args.kwargs["error_code"], "CREDENTIAL_OPERATION_IDS_MALFORMED")
        release.assert_awaited_once()
        provision.assert_not_awaited()

    async def test_malformed_project_operation_json_is_quarantined_and_lease_released(self):
        pool = FakePool()
        provisioner = make_provisioner()
        claim = {
            "lease_token": uuid.uuid4(), "attempt_count": 8,
            "create_attempted_at": object(),
            "neon_operation_ids": "{not-json",
        }
        with (
            patch("tenant_provisioning_service.ensure_tenant_record", new=AsyncMock(return_value={"status": "creating"})),
            patch("tenant_provisioning_service.claim_tenant_lease", new=AsyncMock(return_value=claim)),
            patch("tenant_provisioning_service.mark_tenant_reconciliation_required", new=AsyncMock(return_value=True)) as reconcile,
            patch("tenant_provisioning_service.release_tenant_lease", new=AsyncMock(return_value=True)) as release,
            patch.object(provisioner, "provision_project", new=AsyncMock()) as provision,
        ):
            outcome = await provision_tenant_neon_project(
                pool, provisioner, order_id=ORDER_ID,
                tenant_project_name=TENANT_NAME, neon_org_id=ORG_ID,
                neon_region_id=REGION_ID,
            )
        self.assertEqual(outcome.status, "needs_reconciliation")
        reconcile.assert_awaited_once()
        self.assertEqual(reconcile.await_args.kwargs["error_code"], "NEON_OPERATION_IDS_MALFORMED")
        release.assert_awaited_once()
        provision.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
