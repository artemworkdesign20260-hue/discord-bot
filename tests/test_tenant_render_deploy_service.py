import unittest
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import tenant_render_deploy_service as service


ORDER_ID = 814
TENANT = "grox-order-814-abcdef012345"
COMMIT = "a" * 40
SERVICE_ID = "srv-12345678"
DEPLOY_ID = "dep-12345678"


class FakeConnection:
    @asynccontextmanager
    async def transaction(self):
        yield self


class FakePool:
    def __init__(self):
        self.connection = FakeConnection()

    @asynccontextmanager
    async def acquire(self):
        yield self.connection


class TenantRenderDeployServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pool = FakePool()
        self.claim = {
            "lease_token": uuid.uuid4(),
            "attempt_count": 3,
            "status": "credential_ready",
            "render_service_id": SERVICE_ID,
            "render_deploy_attempted_at": None,
            "render_deploy_intended_commit_sha": None,
            "render_deploy_id": None,
            "render_deploy_commit_sha": None,
        }

    async def test_first_deploy_records_intent_persists_id_and_marks_ready(self):
        async def fake_trigger(**kwargs):
            self.assertTrue(await kwargs["record_deploy_intent"]())
            self.assertTrue(await kwargs["persist_deploy_id"](
                deploy_id=DEPLOY_ID, service_id=SERVICE_ID, commit_id=COMMIT
            ))
            return DEPLOY_ID

        with (
            patch.object(service, "ensure_tenant_record", new=AsyncMock(return_value={"status": "credential_ready"})),
            patch.object(service, "claim_tenant_lease", new=AsyncMock(return_value=self.claim)),
            patch.object(service, "mark_tenant_render_deploy_intent", new=AsyncMock(return_value=True)) as intent,
            patch.object(service, "persist_tenant_render_deploy_id", new=AsyncMock(return_value=True)) as persist,
            patch.object(service, "mark_tenant_ready", new=AsyncMock(return_value=True)) as ready,
            patch.object(service, "release_tenant_lease", new=AsyncMock(return_value=True)) as release,
            patch.object(service, "trigger_tenant_deploy", new=AsyncMock(side_effect=fake_trigger)) as trigger,
            patch.object(service, "wait_for_tenant_deploy", new=AsyncMock(return_value="live")) as wait,
        ):
            result = await service.deploy_tenant_render_service(
                self.pool, order_id=ORDER_ID, tenant_project_name=TENANT,
                neon_org_id="org-test-123", neon_region_id="aws-us-east-2",
                commit_sha=COMMIT, expected_bot_id="12345678901234567", render_api_key="render-key",
                render_request_json=AsyncMock(), health_check=AsyncMock(return_value=True),
            )
        self.assertEqual(result.status, "ready")
        trigger.assert_awaited_once()
        wait.assert_awaited_once()
        intent.assert_awaited_once()
        persist.assert_awaited_once()
        ready.assert_awaited_once()
        release.assert_not_awaited()

    async def test_resume_with_persisted_deploy_id_never_sends_second_post(self):
        self.claim.update({
            "render_deploy_attempted_at": datetime.now(timezone.utc),
            "render_deploy_intended_commit_sha": COMMIT,
            "render_deploy_id": DEPLOY_ID,
            "render_deploy_commit_sha": COMMIT,
        })
        with (
            patch.object(service, "ensure_tenant_record", new=AsyncMock(return_value={"status": "credential_ready"})),
            patch.object(service, "claim_tenant_lease", new=AsyncMock(return_value=self.claim)),
            patch.object(service, "mark_tenant_ready", new=AsyncMock(return_value=True)) as ready,
            patch.object(service, "release_tenant_lease", new=AsyncMock(return_value=True)) as release,
            patch.object(service, "trigger_tenant_deploy", new=AsyncMock()) as trigger,
            patch.object(service, "wait_for_tenant_deploy", new=AsyncMock(return_value="live")) as wait,
        ):
            result = await service.deploy_tenant_render_service(
                self.pool, order_id=ORDER_ID, tenant_project_name=TENANT,
                neon_org_id="org-test-123", neon_region_id="aws-us-east-2",
                commit_sha=COMMIT, expected_bot_id="12345678901234567", render_api_key="render-key",
                render_request_json=AsyncMock(), health_check=AsyncMock(return_value=True),
            )
        self.assertEqual(result.status, "ready")
        trigger.assert_not_awaited()
        wait.assert_awaited_once()
        ready.assert_awaited_once()
        release.assert_not_awaited()

    async def test_interrupted_deploy_intent_without_id_requires_reconciliation(self):
        self.claim["render_deploy_attempted_at"] = datetime.now(timezone.utc)
        self.claim["render_deploy_intended_commit_sha"] = COMMIT
        with (
            patch.object(service, "ensure_tenant_record", new=AsyncMock(return_value={"status": "credential_ready"})),
            patch.object(service, "claim_tenant_lease", new=AsyncMock(return_value=self.claim)),
            patch.object(service, "mark_tenant_reconciliation_required", new=AsyncMock(return_value=True)) as reconcile,
            patch.object(service, "release_tenant_lease", new=AsyncMock(return_value=True)) as release,
            patch.object(service, "reconcile_tenant_deploy", new=AsyncMock(side_effect=service.RenderTenantDeployReconciliationRequired("no unique deploy"))) as recover,
            patch.object(service, "trigger_tenant_deploy", new=AsyncMock()) as trigger,
        ):
            result = await service.deploy_tenant_render_service(
                self.pool, order_id=ORDER_ID, tenant_project_name=TENANT,
                neon_org_id="org-test-123", neon_region_id="aws-us-east-2",
                commit_sha=COMMIT, expected_bot_id="12345678901234567", render_api_key="render-key",
                render_request_json=AsyncMock(), health_check=AsyncMock(return_value=True),
            )
        self.assertEqual(result.status, "needs_reconciliation")
        reconcile.assert_awaited_once()
        trigger.assert_not_awaited()
        recover.assert_awaited_once()
        release.assert_awaited_once()

    async def test_interrupted_intent_recovers_exact_deploy_without_new_post(self):
        self.claim.update({
            "render_deploy_attempted_at": datetime.now(timezone.utc),
            "render_deploy_intended_commit_sha": COMMIT,
        })

        async def recover_exact_deploy(**kwargs):
            self.assertEqual(kwargs["commit_id"], COMMIT)
            self.assertEqual(kwargs["service_id"], SERVICE_ID)
            self.assertTrue(await kwargs["persist_deploy_id"](
                deploy_id=DEPLOY_ID, service_id=SERVICE_ID, commit_id=COMMIT
            ))
            return DEPLOY_ID

        with (
            patch.object(service, "ensure_tenant_record", new=AsyncMock(return_value={"status": "credential_ready"})),
            patch.object(service, "claim_tenant_lease", new=AsyncMock(return_value=self.claim)),
            patch.object(service, "persist_tenant_render_deploy_id", new=AsyncMock(return_value=True)) as persist,
            patch.object(service, "reconcile_tenant_deploy", new=AsyncMock(side_effect=recover_exact_deploy)) as recover,
            patch.object(service, "mark_tenant_ready", new=AsyncMock(return_value=True)) as ready,
            patch.object(service, "release_tenant_lease", new=AsyncMock(return_value=True)) as release,
            patch.object(service, "trigger_tenant_deploy", new=AsyncMock()) as trigger,
            patch.object(service, "wait_for_tenant_deploy", new=AsyncMock(return_value="live")) as wait,
        ):
            result = await service.deploy_tenant_render_service(
                self.pool, order_id=ORDER_ID, tenant_project_name=TENANT,
                neon_org_id="org-test-123", neon_region_id="aws-us-east-2",
                commit_sha=COMMIT, expected_bot_id="12345678901234567", render_api_key="render-key",
                render_request_json=AsyncMock(), health_check=AsyncMock(return_value=True),
            )
        self.assertEqual(result.status, "ready")
        recover.assert_awaited_once()
        persist.assert_awaited_once()
        trigger.assert_not_awaited()
        wait.assert_awaited_once()
        ready.assert_awaited_once()
        release.assert_not_awaited()

    async def test_interrupted_intent_with_changed_commit_is_reconciliation_only(self):
        self.claim.update({
            "render_deploy_attempted_at": datetime.now(timezone.utc),
            "render_deploy_intended_commit_sha": "b" * 40,
        })
        with (
            patch.object(service, "ensure_tenant_record", new=AsyncMock(return_value={"status": "credential_ready"})),
            patch.object(service, "claim_tenant_lease", new=AsyncMock(return_value=self.claim)),
            patch.object(service, "mark_tenant_reconciliation_required", new=AsyncMock(return_value=True)) as reconcile,
            patch.object(service, "release_tenant_lease", new=AsyncMock(return_value=True)),
            patch.object(service, "reconcile_tenant_deploy", new=AsyncMock()) as recover,
            patch.object(service, "trigger_tenant_deploy", new=AsyncMock()) as trigger,
        ):
            result = await service.deploy_tenant_render_service(
                self.pool, order_id=ORDER_ID, tenant_project_name=TENANT,
                neon_org_id="org-test-123", neon_region_id="aws-us-east-2",
                commit_sha=COMMIT, expected_bot_id="12345678901234567", render_api_key="render-key",
                render_request_json=AsyncMock(), health_check=AsyncMock(return_value=True),
            )
        self.assertEqual(result.status, "needs_reconciliation")
        reconcile.assert_awaited_once()
        recover.assert_not_awaited()
        trigger.assert_not_awaited()

    async def test_existing_deploy_commit_mismatch_is_reconciliation_only(self):
        self.claim.update({
            "render_deploy_attempted_at": datetime.now(timezone.utc),
            "render_deploy_id": DEPLOY_ID,
            "render_deploy_intended_commit_sha": "b" * 40,
            "render_deploy_commit_sha": "b" * 40,
        })
        with (
            patch.object(service, "ensure_tenant_record", new=AsyncMock(return_value={"status": "credential_ready"})),
            patch.object(service, "claim_tenant_lease", new=AsyncMock(return_value=self.claim)),
            patch.object(service, "mark_tenant_reconciliation_required", new=AsyncMock(return_value=True)) as reconcile,
            patch.object(service, "release_tenant_lease", new=AsyncMock(return_value=True)),
            patch.object(service, "trigger_tenant_deploy", new=AsyncMock()) as trigger,
        ):
            result = await service.deploy_tenant_render_service(
                self.pool, order_id=ORDER_ID, tenant_project_name=TENANT,
                neon_org_id="org-test-123", neon_region_id="aws-us-east-2",
                commit_sha=COMMIT, expected_bot_id="12345678901234567", render_api_key="render-key",
                render_request_json=AsyncMock(), health_check=AsyncMock(return_value=True),
            )
        self.assertEqual(result.status, "needs_reconciliation")
        reconcile.assert_awaited_once()
        trigger.assert_not_awaited()

    async def test_non_credential_ready_row_is_not_deployed(self):
        with patch.object(
            service, "ensure_tenant_record",
            new=AsyncMock(return_value={"status": "project_created"}),
        ), patch.object(service, "claim_tenant_lease", new=AsyncMock()) as claim:
            result = await service.deploy_tenant_render_service(
                self.pool, order_id=ORDER_ID, tenant_project_name=TENANT,
                neon_org_id="org-test-123", neon_region_id="aws-us-east-2",
                commit_sha=COMMIT, expected_bot_id="12345678901234567", render_api_key="render-key",
                render_request_json=AsyncMock(), health_check=AsyncMock(return_value=True),
            )
        self.assertEqual(result.status, "project_created")
        claim.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
