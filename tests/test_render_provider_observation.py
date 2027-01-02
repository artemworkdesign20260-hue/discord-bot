import asyncio
import unittest

from render_deploy import observe_render_service_via_api


class FakeResponse:
    def __init__(self, status, payload=None, json_error=None):
        self.status = status
        self.payload = payload
        self.json_error = json_error

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self, content_type=None):
        if self.json_error:
            raise self.json_error
        return self.payload


class FakeSession:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    def get(self, url, *, headers):
        self.calls.append((url, headers))
        if self.error:
            raise self.error
        return self.response


class RenderProviderObservationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.identity = {
            "workspace_id": "workspace-qa-123",
            "service_id": "srv-abc123",
            "service_name": "grox-qa-service",
            "owner_id": "owner-123",
            "repo": "owner/repository",
            "branch": "main",
            "root_dir": "generated_projects/qa_job_123",
        }
        self.service = {
            "id": "srv-abc123",
            "name": "grox-qa-service",
            "ownerId": "owner-123",
            "type": "web_service",
            "repo": "https://github.com/owner/repository",
            "branch": "main",
            "rootDir": "generated_projects/qa_job_123",
        }

    async def observe(self, session, **overrides):
        args = {
            "api_key": "test-render-key",
            "service_id": "srv-abc123",
            "service_name": "grox-qa-service",
            "owner_id": "owner-123",
            "repo": "owner/repository",
            "branch": "main",
            "root_dir": "generated_projects/qa_job_123",
            "previously_verified_identity": self.identity,
            "credential_workspace_id": "workspace-qa-123",
        }
        args.update(overrides)
        return await observe_render_service_via_api(session, **args)

    async def test_authenticated_get_confirms_exact_matching_service(self):
        session = FakeSession(FakeResponse(200, self.service))
        result = await self.observe(session)
        self.assertEqual(result, "PRESENT")
        self.assertEqual(
            session.calls[0][0],
            "https://api.render.com/v1/services/srv-abc123",
        )
        self.assertEqual(
            session.calls[0][1]["Authorization"],
            "Bearer test-render-key",
        )
        self.assertEqual(session.calls[0][1]["Accept"], "application/json")

    async def test_authenticated_404_only_confirms_absence_for_exact_saved_identity(self):
        session = FakeSession(FakeResponse(404, {"message": "not found"}))
        self.assertEqual(await self.observe(session), "ABSENT")

    async def test_authorization_rate_limit_and_server_errors_are_unknown(self):
        for status in (401, 403, 410, 429, 500, 503):
            with self.subTest(status=status):
                session = FakeSession(FakeResponse(status, {"error": "unavailable"}))
                self.assertEqual(await self.observe(session), "UNKNOWN")

    async def test_mismatched_service_or_workspace_never_confirms_state(self):
        mismatched_service = dict(self.service, ownerId="other-owner")
        session = FakeSession(FakeResponse(200, mismatched_service))
        self.assertEqual(await self.observe(session), "UNKNOWN")

        session = FakeSession(FakeResponse(404))
        self.assertEqual(
            await self.observe(session, credential_workspace_id="workspace-other-999"),
            "UNKNOWN",
        )

    async def test_incomplete_or_changed_persisted_identity_never_confirms_absence(self):
        incomplete = dict(self.identity)
        incomplete.pop("root_dir")
        session = FakeSession(FakeResponse(404))
        self.assertEqual(
            await self.observe(session, previously_verified_identity=incomplete),
            "UNKNOWN",
        )

        changed = dict(self.identity, service_name="other-service")
        session = FakeSession(FakeResponse(404))
        self.assertEqual(
            await self.observe(session, previously_verified_identity=changed),
            "UNKNOWN",
        )

    async def test_transport_and_json_failures_are_unknown(self):
        session = FakeSession(error=asyncio.TimeoutError())
        self.assertEqual(await self.observe(session), "UNKNOWN")

        session = FakeSession(FakeResponse(200, json_error=ValueError("bad json")))
        self.assertEqual(await self.observe(session), "UNKNOWN")

    async def test_invalid_credentials_or_service_id_fail_before_request(self):
        session = FakeSession(FakeResponse(404))
        self.assertEqual(await self.observe(session, api_key=" key "), "UNKNOWN")
        self.assertEqual(await self.observe(session, service_id="../other"), "UNKNOWN")
        self.assertEqual(session.calls, [])


if __name__ == "__main__":
    unittest.main()
