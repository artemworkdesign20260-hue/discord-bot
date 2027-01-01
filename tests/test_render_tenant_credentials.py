from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from render_tenant_credentials import (
    RenderTenantCredentialError,
    store_tenant_database_url_in_render,
)


SERVICE_ID = "srv-12345678"
SERVICE_NAME = "tenant-bot-921"
OWNER_ID = "tea-test-123"
REPO = "owner/project"
BRANCH = "tenant-branch-921"
ROOT_DIR = "projects/tenant-921"
ROLE_NAME = "grox_runtime_921"
DATABASE_NAME = "neondb"
EXPECTED_HOSTNAME = "ep-test.us-east-2.aws.neon.tech"
DATABASE_URL = (
    "postgresql://grox_runtime_921:private-value@"
    "ep-test.us-east-2.aws.neon.tech/neondb?sslmode=require&channel_binding=require"
)


def service_record():
    return {
        "id": SERVICE_ID,
        "name": SERVICE_NAME,
        "ownerId": OWNER_ID,
        "type": "web_service",
        "repo": "https://github.com/owner/project.git",
        "branch": BRANCH,
        "rootDir": ROOT_DIR,
    }


class RenderTenantCredentialHandoffTests(IsolatedAsyncioTestCase):
    def make_request(self, *, env_pages=None, service=None, put_status=200, put_error=None, put_readback=None):
        calls = []
        pages = list(env_pages or [[]])

        async def request(method, url, *, headers, params, payload):
            calls.append((method, url, params, payload))
            if url.endswith(f"/services/{SERVICE_ID}"):
                return 200, service if service is not None else service_record()
            if url.endswith("/env-vars") and method == "GET":
                if any(call[0] == "PUT" for call in calls) and put_readback is not None:
                    return 200, put_readback
                if (
                    any(call[0] == "PUT" for call in calls)
                    and put_error is None
                    and put_status == 200
                ):
                    return 200, [{"envVar": {"key": "DATABASE_URL", "value": DATABASE_URL}}]
                if pages:
                    return 200, pages.pop(0)
                return 200, []
            if url.endswith("/env-vars/DATABASE_URL") and method == "PUT":
                if put_error:
                    raise put_error
                return put_status, {}
            raise AssertionError(f"Unexpected Render request: {method} {url}")

        return AsyncMock(side_effect=request), calls

    async def deliver(self, request_json, **overrides):
        args = {
            "api_key": "render-api-key",
            "service_id": SERVICE_ID,
            "service_name": SERVICE_NAME,
            "owner_id": OWNER_ID,
            "repo": REPO,
            "branch": BRANCH,
            "root_dir": ROOT_DIR,
            "role_name": ROLE_NAME,
            "database_name": DATABASE_NAME,
            "expected_hostname": EXPECTED_HOSTNAME,
            "database_url": DATABASE_URL,
            "request_json": request_json,
            "ensure_live_lease": AsyncMock(return_value=True),
            **overrides,
        }
        return await store_tenant_database_url_in_render(**args)

    async def test_updates_only_database_url_after_exact_service_identity_check(self):
        request, calls = self.make_request()
        self.assertTrue(await self.deliver(request))
        self.assertEqual(calls[0][0], "GET")
        self.assertEqual(calls[1][0], "GET")
        self.assertEqual(calls[2][0], "PUT")
        self.assertTrue(calls[2][1].endswith("/env-vars/DATABASE_URL"))
        self.assertEqual(calls[2][3], {"value": DATABASE_URL})
        self.assertEqual([call[0] for call in calls], ["GET", "GET", "PUT", "GET"])
        self.assertFalse(any("replace" in str(call) for call in calls))

    async def test_successful_put_requires_exact_secret_readback(self):
        request, calls = self.make_request(
            put_readback=[{"envVar": {"key": "DATABASE_URL", "value": "postgresql://wrong"}}]
        )
        with self.assertRaisesRegex(RenderTenantCredentialError, "read-back did not confirm"):
            await self.deliver(request)
        self.assertEqual([call[0] for call in calls], ["GET", "GET", "PUT", "GET"])

    async def test_lease_loss_after_render_put_prevents_success_report(self):
        request, calls = self.make_request()
        lease_check = AsyncMock(side_effect=[True, False])
        with self.assertRaisesRegex(RenderTenantCredentialError, "lost after Render secret delivery"):
            await self.deliver(request, ensure_live_lease=lease_check)
        self.assertEqual([call[0] for call in calls], ["GET", "GET", "PUT", "GET"])
        self.assertEqual(lease_check.await_count, 2)

    async def test_lease_loss_after_ambiguous_put_reconciliation_prevents_success_report(self):
        calls = []
        async def request(method, url, *, headers, params, payload):
            calls.append((method, url))
            if url.endswith(f"/services/{SERVICE_ID}"):
                return 200, service_record()
            if url.endswith("/env-vars") and method == "GET":
                if any(item[0] == "PUT" for item in calls):
                    return 200, [{"envVar": {"key": "DATABASE_URL", "value": DATABASE_URL}}]
                return 200, []
            if url.endswith("/env-vars/DATABASE_URL") and method == "PUT":
                raise TimeoutError("response lost")
            raise AssertionError(f"Unexpected request: {method} {url}")

        request_json = AsyncMock(side_effect=request)
        lease_check = AsyncMock(side_effect=[True, False])
        with self.assertRaisesRegex(RenderTenantCredentialError, "lost while reconciling"):
            await self.deliver(request_json, ensure_live_lease=lease_check)
        self.assertEqual([method for method, _ in calls].count("PUT"), 1)
        self.assertEqual(lease_check.await_count, 2)

    async def test_lease_loss_after_render_reads_blocks_secret_write(self):
        request, calls = self.make_request()
        lease_check = AsyncMock(return_value=False)
        with self.assertRaises(RenderTenantCredentialError):
            await self.deliver(request, ensure_live_lease=lease_check)
        self.assertEqual([call[0] for call in calls], ["GET", "GET"])
        lease_check.assert_awaited_once()

    async def test_service_identity_mismatch_blocks_secret_write(self):
        bad_service = service_record()
        bad_service["repo"] = "https://github.com/other/repo.git"
        request, calls = self.make_request(service=bad_service)
        with self.assertRaises(RenderTenantCredentialError):
            await self.deliver(request)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "GET")

    async def test_unexpected_service_id_blocks_secret_write(self):
        wrong_service = service_record()
        wrong_service["id"] = "srv-87654321"
        request, calls = self.make_request(service=wrong_service)
        with self.assertRaises(RenderTenantCredentialError):
            await self.deliver(request)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "GET")

    async def test_wrong_tenant_neon_endpoint_host_is_rejected_before_api_call(self):
        request, calls = self.make_request()
        wrong_host = DATABASE_URL.replace(EXPECTED_HOSTNAME, "ep-other.us-east-2.aws.neon.tech")
        with self.assertRaises(ValueError):
            await self.deliver(request, database_url=wrong_host)
        self.assertEqual(calls, [])

    async def test_rejects_wrong_role_database_or_non_neon_uri_before_api_call(self):
        request, calls = self.make_request()
        for value in (
            "postgresql://neondb_owner:secret@ep-test.neon.tech/neondb?sslmode=require",
            "postgresql://grox_runtime_921:secret@other.example.com/neondb?sslmode=require",
            "postgresql://grox_runtime_921:secret@ep-test.neon.tech/otherdb?sslmode=require",
            "postgresql://grox_runtime_921:secret@ep-test.neon.tech/neondb",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                await self.deliver(request, database_url=value)
        self.assertEqual(calls, [])

    async def test_malformed_env_listing_fails_before_secret_update(self):
        request, calls = self.make_request(env_pages=[["malformed-entry"]])
        with self.assertRaises(RenderTenantCredentialError):
            await self.deliver(request)
        self.assertEqual([call[0] for call in calls], ["GET", "GET"])

    async def test_existing_different_database_url_is_not_overwritten(self):
        request, calls = self.make_request(
            env_pages=[[{"envVar": {"key": "DATABASE_URL", "value": "postgresql://other"}}]]
        )
        with self.assertRaises(RenderTenantCredentialError):
            await self.deliver(request)
        self.assertEqual([call[0] for call in calls], ["GET", "GET"])

    async def test_ambiguous_put_is_reconciled_by_read_without_second_put(self):
        calls = []
        async def request(method, url, *, headers, params, payload):
            calls.append((method, url))
            if url.endswith(f"/services/{SERVICE_ID}"):
                return 200, service_record()
            if url.endswith("/env-vars") and method == "GET":
                if any(item[0] == "PUT" for item in calls):
                    return 200, [{"envVar": {"key": "DATABASE_URL", "value": DATABASE_URL}}]
                return 200, []
            if url.endswith("/env-vars/DATABASE_URL") and method == "PUT":
                raise TimeoutError("response lost")
            raise AssertionError(f"Unexpected request: {method} {url}")

        request_json = AsyncMock(side_effect=request)
        self.assertTrue(await self.deliver(request_json))
        self.assertEqual([method for method, _ in calls].count("PUT"), 1)
        self.assertEqual([method for method, _ in calls].count("GET"), 3)

    async def test_ambiguous_put_without_matching_value_fails_without_retry(self):
        request, calls = self.make_request(put_error=TimeoutError("response lost"))
        with self.assertRaises(RenderTenantCredentialError):
            await self.deliver(request)
        self.assertEqual([call[0] for call in calls].count("PUT"), 1)

    async def test_same_existing_value_is_idempotent(self):
        request, calls = self.make_request(
            env_pages=[[{"envVar": {"key": "DATABASE_URL", "value": DATABASE_URL}}]]
        )
        self.assertTrue(await self.deliver(request))
        self.assertEqual([call[0] for call in calls], ["GET", "GET"])
