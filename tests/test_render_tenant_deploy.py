from datetime import datetime, timezone
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from render_tenant_deploy import (
    RenderTenantDeployError,
    RenderTenantDeployReconciliationRequired,
    reconcile_tenant_deploy,
    trigger_tenant_deploy,
    wait_for_tenant_deploy,
)


SERVICE_ID = "srv-12345678"
DEPLOY_ID = "dep-12345678"
COMMIT_ID = "a" * 40
DEPLOY_URL = f"https://api.render.com/v1/services/{SERVICE_ID}/deploys"
DETAIL_URL = f"{DEPLOY_URL}/{DEPLOY_ID}"
SERVICE_URL_PUBLIC = "https://tenant-bot.onrender.com"


def deploy(status="created", deploy_id=DEPLOY_ID, commit_id=COMMIT_ID, created_at="2026-12-31T00:00:01Z"):
    return {
        "id": deploy_id,
        "commit": {"id": commit_id},
        "trigger": "api",
        "status": status,
        "createdAt": created_at,
    }


class RenderTenantDeployTests(IsolatedAsyncioTestCase):
    async def test_crash_recovery_finds_one_exact_deploy_and_persists_id(self):
        calls = []
        persist = AsyncMock(return_value=True)

        async def request(method, url, *, headers, params, payload):
            calls.append((method, url, params, payload))
            return 200, [{"deploy": deploy(), "cursor": "cursor-1"}]

        result = await reconcile_tenant_deploy(
            api_key="render-secret", service_id=SERVICE_ID, commit_id=COMMIT_ID,
            intent_at=datetime(2026, 12, 31, tzinfo=timezone.utc),
            request_json=request, persist_deploy_id=persist,
        )
        self.assertEqual(result, DEPLOY_ID)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "GET")
        self.assertEqual(calls[0][2]["createdAfter"], "2026-12-31T00:00:00.000000Z")
        persist.assert_awaited_once_with(
            deploy_id=DEPLOY_ID, service_id=SERVICE_ID, commit_id=COMMIT_ID
        )

    async def test_crash_recovery_no_match_is_manual_and_never_persists(self):
        persist = AsyncMock(return_value=True)
        request = AsyncMock(return_value=(200, []))
        with self.assertRaises(RenderTenantDeployReconciliationRequired):
            await reconcile_tenant_deploy(
                api_key="render-secret", service_id=SERVICE_ID, commit_id=COMMIT_ID,
                intent_at=datetime(2026, 12, 31, tzinfo=timezone.utc),
                request_json=request, persist_deploy_id=persist,
            )
        request.assert_awaited_once()
        persist.assert_not_awaited()

    async def test_crash_recovery_multiple_matches_are_ambiguous(self):
        persist = AsyncMock(return_value=True)
        request = AsyncMock(return_value=(200, [
            {"deploy": deploy(), "cursor": "cursor-1"},
            {"deploy": deploy(deploy_id="dep-87654321"), "cursor": "cursor-2"},
        ]))
        with self.assertRaises(RenderTenantDeployReconciliationRequired):
            await reconcile_tenant_deploy(
                api_key="render-secret", service_id=SERVICE_ID, commit_id=COMMIT_ID,
                intent_at=datetime(2026, 12, 31, tzinfo=timezone.utc),
                request_json=request, persist_deploy_id=persist,
            )
        persist.assert_not_awaited()

    async def test_crash_recovery_ignores_wrong_commit_and_pre_intent_deploys(self):
        persist = AsyncMock(return_value=True)
        request = AsyncMock(return_value=(200, [
            {"deploy": deploy(commit_id="b" * 40), "cursor": "cursor-1"},
            {"deploy": deploy(created_at="2026-12-30T23:59:59Z"), "cursor": "cursor-2"},
        ]))
        with self.assertRaises(RenderTenantDeployReconciliationRequired):
            await reconcile_tenant_deploy(
                api_key="render-secret", service_id=SERVICE_ID, commit_id=COMMIT_ID,
                intent_at=datetime(2026, 12, 31, tzinfo=timezone.utc),
                request_json=request, persist_deploy_id=persist,
            )
        persist.assert_not_awaited()

    async def test_crash_recovery_paginates_and_finds_match_on_second_page(self):
        calls = []
        first_page = [
            {"deploy": deploy(deploy_id=f"dep-{index:08d}", commit_id="b" * 40),
             "cursor": f"cursor-{index}"}
            for index in range(100)
        ]
        first_page[-1]["cursor"] = "page-1-cursor"

        async def request(method, url, *, headers, params, payload):
            calls.append(params.copy())
            if "cursor" not in params:
                return 200, first_page
            return 200, [{"deploy": deploy(), "cursor": "page-2-cursor"}]

        persist = AsyncMock(return_value=True)
        result = await reconcile_tenant_deploy(
            api_key="render-secret", service_id=SERVICE_ID, commit_id=COMMIT_ID,
            intent_at=datetime(2026, 12, 31, tzinfo=timezone.utc),
            request_json=request, persist_deploy_id=persist,
        )
        self.assertEqual(result, DEPLOY_ID)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["cursor"], "page-1-cursor")
        persist.assert_awaited_once()

    async def test_crash_recovery_repeated_cursor_fails_closed(self):
        page = [
            {"deploy": deploy(deploy_id=f"dep-{index:08d}", commit_id="b" * 40),
             "cursor": f"cursor-{index}"}
            for index in range(100)
        ]
        request = AsyncMock(return_value=(200, page))
        with self.assertRaises(RenderTenantDeployReconciliationRequired):
            await reconcile_tenant_deploy(
                api_key="render-secret", service_id=SERVICE_ID, commit_id=COMMIT_ID,
                intent_at=datetime(2026, 12, 31, tzinfo=timezone.utc),
                request_json=request, persist_deploy_id=AsyncMock(return_value=True),
            )
        self.assertEqual(request.await_count, 2)

    async def test_crash_recovery_rejects_full_page_limit_without_proving_end(self):
        page = [
            {"deploy": deploy(deploy_id=f"dep-{index:08d}", commit_id="b" * 40),
             "cursor": f"cursor-{index}"}
            for index in range(100)
        ]
        with self.assertRaises(RenderTenantDeployReconciliationRequired):
            await reconcile_tenant_deploy(
                api_key="render-secret", service_id=SERVICE_ID, commit_id=COMMIT_ID,
                intent_at=datetime(2026, 12, 31, tzinfo=timezone.utc),
                request_json=AsyncMock(return_value=(200, page)),
                persist_deploy_id=AsyncMock(return_value=True),
                max_pages=1,
            )

    async def test_crash_recovery_rejects_invalid_timestamp_before_provider_call(self):
        request = AsyncMock()
        with self.assertRaises(RenderTenantDeployReconciliationRequired):
            await reconcile_tenant_deploy(
                api_key="render-secret", service_id=SERVICE_ID, commit_id=COMMIT_ID,
                intent_at="not-a-timestamp", request_json=request,
                persist_deploy_id=AsyncMock(return_value=True),
            )
        request.assert_not_awaited()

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
            return 200, [{"deploy": deploy(), "cursor": "cursor-1"}]

        result = await trigger_tenant_deploy(
            api_key="render-secret", service_id=SERVICE_ID, commit_id=COMMIT_ID,
            request_json=request, record_deploy_intent=AsyncMock(return_value=True),
            persist_deploy_id=AsyncMock(return_value=True),
            now=lambda: datetime(2026, 12, 31, tzinfo=timezone.utc),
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
            return 200, [{"deploy": deploy(), "cursor": "cursor-1"}, {"deploy": deploy(deploy_id="dep-87654321"), "cursor": "cursor-2"}]

        with self.assertRaises(RenderTenantDeployReconciliationRequired):
            await trigger_tenant_deploy(
                api_key="render-secret", service_id=SERVICE_ID, commit_id=COMMIT_ID,
                request_json=request, record_deploy_intent=AsyncMock(return_value=True),
                persist_deploy_id=AsyncMock(return_value=True),
                now=lambda: datetime(2026, 12, 31, tzinfo=timezone.utc),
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
