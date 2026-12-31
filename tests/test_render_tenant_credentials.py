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
SERVICE_URL = f"https://api.render.com/v1/services/{SERVICE_ID}"
ENV_URL = f"{SERVICE_URL}/env-vars/DATABASE_URL"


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
    def make_request(
        self, *, env_status=404, env_body=None, service=None,
        put_status=200, put_error=None,
    ):
        calls = []
        current_env_status = env_status
        current_env_body = env_body

        async def request(method, url, *, headers, params, payload):
            nonlocal current_env_status, current_env_body
            calls.append((method, url, params, payload))
            if url == SERVICE_URL and method == "GET":
                return 200, service if service is not None else service_record()
            if url == ENV_URL and method == "GET":
                return current_env_status, current_env_body or {}
            if url == ENV_URL and method == "PUT":
                if put_error:
                    raise put_error
                if put_status == 200:
                    current_env_status = 200
                    current_env_body = {"key": "DATABASE_URL", "value": DATABASE_URL}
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
            **overrides,
        }
        return await store_tenant_database_url_in_render(**args)

    async def test_updates_only_database_url_after_exact_service_identity_check(self):
        request, calls = self.make_request()
        self.assertTrue(await self.deliver(request))
        self.assertEqual([call[0] for call in calls], ["GET", "GET", "PUT"])
        self.assertEqual(calls[1][1], ENV_URL)
        self.assertEqual(calls[2][1], ENV_URL)
        self.assertEqual(calls[2][3], {"value": DATABASE_URL})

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

    async def test_malformed_direct_env_response_fails_before_secret_update(self):
        request, calls = self.make_request(env_status=200, env_body={"unexpected": "shape"})
        with self.assertRaises(RenderTenantCredentialError):
            await self.deliver(request)
        self.assertEqual([call[0] for call in calls], ["GET", "GET"])

    async def test_existing_different_database_url_is_not_overwritten(self):
        request, calls = self.make_request(
            env_status=200,
            env_body={"key": "DATABASE_URL", "value": "postgresql://other"},
        )
        with self.assertRaises(RenderTenantCredentialError):
            await self.deliver(request)
        self.assertEqual([call[0] for call in calls], ["GET", "GET"])

    async def test_ambiguous_put_is_reconciled_by_read_without_second_put(self):
        calls = []
        env_state = {"status": 404, "body": {}}

        async def request(method, url, *, headers, params, payload):
            calls.append((method, url))
            if url == SERVICE_URL and method == "GET":
                return 200, service_record()
            if url == ENV_URL and method == "GET":
                return env_state["status"], env_state["body"]
            if url == ENV_URL and method == "PUT":
                env_state.update(status=200, body={"key": "DATABASE_URL", "value": DATABASE_URL})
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
            env_status=200,
            env_body={"key": "DATABASE_URL", "value": DATABASE_URL},
        )
        self.assertTrue(await self.deliver(request))
        self.assertEqual([call[0] for call in calls], ["GET", "GET"])

    async def test_direct_lookup_404_means_absent_but_other_errors_fail_closed(self):
        request, calls = self.make_request(env_status=429, env_body={})
        with self.assertRaises(RenderTenantCredentialError):
            await self.deliver(request)
        self.assertEqual([call[0] for call in calls], ["GET", "GET"])
