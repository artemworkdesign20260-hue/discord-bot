from datetime import datetime, timezone
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from render_tenant_deploy import (
    RenderTenantDeployError,
    RenderTenantDeployReconciliationRequired,
    trigger_tenant_deploy,
    wait_for_tenant_deploy,
)


SERVICE_ID = "srv-12345678"
DEPLOY_ID = "dep-12345678"
COMMIT_ID = "a" * 40
DEPLOY_URL = f"https://api.render.com/v1/services/{SERVICE_ID}/deploys"
DETAIL_URL = f"{DEPLOY_URL}/{DEPLOY_ID}"
SERVICE_URL_PUBLIC = "https://tenant-bot.onrender.com"


def deploy(status="created", deploy_id=DEPLOY_ID, commit_id=COMMIT_ID):
    return {
        "id": deploy_id,
        "commit": {"id": commit_id},
        "trigger": "api",
        "status": status,
    }


class RenderTenantDeployTests(IsolatedAsyncioTestCase):
    async def test_trigger_records_intent_posts_once_and_persists_exact_deploy_id(self):
        calls = []

        async def request(method, url, *, headers, params, payload):
            calls.append((method, url, params, payload))
            return 201, deploy()

        intent = AsyncMock(return_value=True)
        persist = AsyncMock(return_value=True)
        result = await trigger_tenant_deploy(
            api_key="render-secret", service_id=SERVICE_ID, commit_id=COMMIT_ID,
            request_json=request, record_deploy_intent=intent,
            persist_deploy_id=persist,
            now=lambda: datetime(2026, 12, 31, tzinfo=timezone.utc),
        )
        self.assertEqual(result, DEPLOY_ID)
        intent.assert_awaited_once()
        persist.assert_awaited_once_with(
            deploy_id=DEPLOY_ID, service_id=SERVICE_ID, commit_id=COMMIT_ID
        )
        self.assertEqual([x[0] for x in calls], ["POST"])
        self.assertEqual(calls[0][3], {"commitId": COMMIT_ID, "clearCache": "do_not_clear"})

    async def test_missing_durable_intent_blocks_post(self):
        request = AsyncMock()
        with self.assertRaises(RenderTenantDeployReconciliationRequired):
            await trigger_tenant_deploy(
                api_key="render-secret", service_id=SERVICE_ID, commit_id=COMMIT_ID,
                request_json=request, record_deploy_intent=AsyncMock(return_value=False),
                persist_deploy_id=AsyncMock(return_value=True),
            )
        request.assert_not_awaited()

    async def test_ambiguous_post_reconciles_exact_commit_without_second_post(self):
        calls = []

        async def request(method, url, *, headers, params, payload):
            calls.append((method, url, params, payload))
            if method == "POST":
                raise TimeoutError("network timeout")
            return 200, [{"deploy": deploy()}]

        result = await trigger_tenant_deploy(
            api_key="render-secret", service_id=SERVICE_ID, commit_id=COMMIT_ID,
            request_json=request, record_deploy_intent=AsyncMock(return_value=True),
            persist_deploy_id=AsyncMock(return_value=True),
        )
        self.assertEqual(result, DEPLOY_ID)
        self.assertEqual([x[0] for x in calls], ["POST", "GET"])

    async def test_ambiguous_post_without_exact_match_never_retries(self):
        calls = []

        async def request(method, url, *, headers, params, payload):
            calls.append(method)
            if method == "POST":
                raise TimeoutError()
            return 200, []

        with self.assertRaises(RenderTenantDeployReconciliationRequired):
            await trigger_tenant_deploy(
                api_key="render-secret", service_id=SERVICE_ID, commit_id=COMMIT_ID,
                request_json=request, record_deploy_intent=AsyncMock(return_value=True),
                persist_deploy_id=AsyncMock(return_value=True),
            )
        self.assertEqual(calls, ["POST", "GET"])

    async def test_multiple_reconciliation_matches_are_ambiguous(self):
        async def request(method, url, *, headers, params, payload):
            if method == "POST":
                raise TimeoutError()
            return 200, [{"deploy": deploy()}, {"deploy": deploy(deploy_id="dep-87654321")}]

        with self.assertRaises(RenderTenantDeployReconciliationRequired):
            await trigger_tenant_deploy(
                api_key="render-secret", service_id=SERVICE_ID, commit_id=COMMIT_ID,
                request_json=request, record_deploy_intent=AsyncMock(return_value=True),
                persist_deploy_id=AsyncMock(return_value=True),
            )

    async def test_mismatched_commit_response_is_not_persisted(self):
        persist = AsyncMock(return_value=True)

        async def request(method, url, *, headers, params, payload):
            return 201, deploy(commit_id="b" * 40)

        with self.assertRaises(RenderTenantDeployReconciliationRequired):
            await trigger_tenant_deploy(
                api_key="render-secret", service_id=SERVICE_ID, commit_id=COMMIT_ID,
                request_json=request, record_deploy_intent=AsyncMock(return_value=True),
                persist_deploy_id=persist,
            )
        persist.assert_not_awaited()

    async def test_failed_deploy_id_persistence_does_not_report_success(self):
        async def request(method, url, *, headers, params, payload):
            return 201, deploy()

        with self.assertRaises(RenderTenantDeployReconciliationRequired):
            await trigger_tenant_deploy(
                api_key="render-secret", service_id=SERVICE_ID, commit_id=COMMIT_ID,
                request_json=request, record_deploy_intent=AsyncMock(return_value=True),
                persist_deploy_id=AsyncMock(return_value=False),
            )

    async def test_bad_commit_sha_is_rejected_before_provider_call(self):
        request = AsyncMock()
        with self.assertRaises(ValueError):
            await trigger_tenant_deploy(
                api_key="render-secret", service_id=SERVICE_ID, commit_id="main",
                request_json=request, record_deploy_intent=AsyncMock(return_value=True),
                persist_deploy_id=AsyncMock(return_value=True),
            )
        request.assert_not_awaited()

    async def test_waits_until_live_then_checks_exact_health_url(self):
        calls = []

        async def request(method, url, *, headers, params, payload):
            calls.append((method, url))
            if url == f"https://api.render.com/v1/services/{SERVICE_ID}":
                return 200, {"id": SERVICE_ID, "url": SERVICE_URL_PUBLIC}
            return 200, deploy(status="live")

        health = AsyncMock(return_value=True)
        result = await wait_for_tenant_deploy(
            api_key="render-secret", service_id=SERVICE_ID, deploy_id=DEPLOY_ID,
            request_json=request, health_check=health,
            expected_bot_id="12345678901234567",
        )
        self.assertEqual(result, "live")
        self.assertEqual(calls, [
            ("GET", f"https://api.render.com/v1/services/{SERVICE_ID}"),
            ("GET", DETAIL_URL),
        ])
        health.assert_awaited_once_with(SERVICE_URL_PUBLIC + "/health", expected_bot_id="12345678901234567")

    async def test_invalid_expected_bot_id_is_rejected_before_provider_call(self):
        request = AsyncMock()
        with self.assertRaises(ValueError):
            await wait_for_tenant_deploy(
                api_key="render-secret", service_id=SERVICE_ID, deploy_id=DEPLOY_ID,
                request_json=request, health_check=AsyncMock(return_value=True),
                expected_bot_id="not-a-discord-id",
            )
        request.assert_not_awaited()

    async def test_failed_deploy_never_calls_health_check(self):
        async def request(method, url, *, headers, params, payload):
            if url == f"https://api.render.com/v1/services/{SERVICE_ID}":
                return 200, {"id": SERVICE_ID, "url": SERVICE_URL_PUBLIC}
            return 200, deploy(status="build_failed")

        health = AsyncMock(return_value=True)
        with self.assertRaises(RenderTenantDeployError):
            await wait_for_tenant_deploy(
                api_key="render-secret", service_id=SERVICE_ID, deploy_id=DEPLOY_ID,
                request_json=request, health_check=health,
            )
        health.assert_not_awaited()

    async def test_live_deploy_with_failed_health_is_not_success(self):
        async def request(method, url, *, headers, params, payload):
            if url == f"https://api.render.com/v1/services/{SERVICE_ID}":
                return 200, {"id": SERVICE_ID, "url": SERVICE_URL_PUBLIC}
            return 200, deploy(status="live")

        with self.assertRaises(RenderTenantDeployReconciliationRequired):
            await wait_for_tenant_deploy(
                api_key="render-secret", service_id=SERVICE_ID, deploy_id=DEPLOY_ID,
                request_json=request, health_check=AsyncMock(return_value=False),
            )

    async def test_rejects_unverified_service_hostname_before_health_probe(self):
        async def request(method, url, *, headers, params, payload):
            return 200, {"id": SERVICE_ID, "url": "https://attacker.example"}

        health = AsyncMock(return_value=True)
        with self.assertRaises(RenderTenantDeployReconciliationRequired):
            await wait_for_tenant_deploy(
                api_key="render-secret", service_id=SERVICE_ID, deploy_id=DEPLOY_ID,
                request_json=request, health_check=health,
            )
        health.assert_not_awaited()

    async def test_unknown_deploy_status_fails_closed(self):
        async def request(method, url, *, headers, params, payload):
            if url == f"https://api.render.com/v1/services/{SERVICE_ID}":
                return 200, {"id": SERVICE_ID, "url": SERVICE_URL_PUBLIC}
            return 200, deploy(status="mystery")

        with self.assertRaises(RenderTenantDeployReconciliationRequired):
            await wait_for_tenant_deploy(
                api_key="render-secret", service_id=SERVICE_ID, deploy_id=DEPLOY_ID,
                request_json=request, health_check=AsyncMock(return_value=True),
            )
