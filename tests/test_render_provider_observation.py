import asyncio
import unittest

from render_deploy import observe_render_service_via_api, render_verified_identity_from_order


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
    def __init__(self, responses=None, error_at=None, error=None):
        self.responses = list(responses or [])
        self.error_at = error_at
        self.error = error
        self.calls = []

    def get(self, url, *, headers):
        self.calls.append((url, headers))
        if self.error is not None and len(self.calls) == self.error_at:
            raise self.error
        if not self.responses:
            raise AssertionError("unexpected additional HTTP request")
        return self.responses.pop(0)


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
        self.owners = [{"owner": {"id": "workspace-qa-123"}}]

    def session(self, service_response):
        return FakeSession([
            FakeResponse(200, self.owners),
            service_response,
        ])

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
        session = self.session(FakeResponse(200, self.service))
        result = await self.observe(session)
        self.assertEqual(result, "PRESENT")
        self.assertEqual(
            [call[0] for call in session.calls],
            [
                "https://api.render.com/v1/owners",
                "https://api.render.com/v1/services/srv-abc123",
            ],
        )
        for _, headers in session.calls:
            self.assertEqual(headers["Authorization"], "Bearer test-render-key")
            self.assertEqual(headers["Accept"], "application/json")

    async def test_authenticated_404_only_confirms_absence_for_exact_saved_identity(self):
        session = self.session(FakeResponse(404, {"message": "not found"}))
        self.assertEqual(await self.observe(session), "ABSENT")

    async def test_authorization_rate_limit_and_server_errors_are_unknown(self):
        for status in (401, 403, 410, 429, 500, 503):
            with self.subTest(status=status):
                session = self.session(FakeResponse(status, {"error": "unavailable"}))
                self.assertEqual(await self.observe(session), "UNKNOWN")

    async def test_api_key_must_authorize_the_exact_persisted_workspace(self):
        session = FakeSession([
            FakeResponse(200, [{"owner": {"id": "workspace-other-999"}}]),
        ])
        self.assertEqual(await self.observe(session), "UNKNOWN")
        self.assertEqual(len(session.calls), 1)

        session = FakeSession([FakeResponse(403, {"error": "forbidden"})])
        self.assertEqual(await self.observe(session), "UNKNOWN")
        self.assertEqual(len(session.calls), 1)

    async def test_api_key_with_multiple_distinct_workspaces_is_not_treated_as_isolated(self):
        session = FakeSession([
            FakeResponse(200, [
                {"owner": {"id": "workspace-qa-123"}},
                {"owner": {"id": "workspace-other-999"}},
            ]),
        ])
        self.assertEqual(await self.observe(session), "UNKNOWN")
        # Reject the broad credential before requesting any service details.
        self.assertEqual(len(session.calls), 1)

        # Duplicate entries for the same workspace do not broaden the scope.
        session = FakeSession([
            FakeResponse(200, [
                {"owner": {"id": "workspace-qa-123"}},
                {"owner": {"id": "workspace-qa-123"}},
            ]),
            FakeResponse(200, self.service),
        ])
        self.assertEqual(await self.observe(session), "PRESENT")
        self.assertEqual(len(session.calls), 2)

    async def test_accepts_documented_owner_list_shapes_and_uses_same_scope(self):
        for owners_payload in (
            [{"owner": {"id": "workspace-qa-123"}}],
            [{"id": "workspace-qa-123"}],
            {"owners": [{"owner": {"id": "workspace-qa-123"}}]},
            {"items": [{"id": "workspace-qa-123"}]},
        ):
            with self.subTest(owners_payload=owners_payload):
                session = FakeSession([
                    FakeResponse(200, owners_payload),
                    FakeResponse(200, self.service),
                ])
                self.assertEqual(await self.observe(session), "PRESENT")
                self.assertEqual(len(session.calls), 2)

    async def test_service_read_transport_and_invalid_status_fail_closed(self):
        session = FakeSession(
            [FakeResponse(200, self.owners)],
            error_at=2,
            error=asyncio.TimeoutError(),
        )
        self.assertEqual(await self.observe(session), "UNKNOWN")
        self.assertEqual(len(session.calls), 2)

        for invalid_status in (True, False, "404", None):
            with self.subTest(invalid_status=invalid_status):
                session = self.session(FakeResponse(invalid_status))
                self.assertEqual(await self.observe(session), "UNKNOWN")

    async def test_malformed_owner_scope_response_fails_closed(self):
        for payload in (None, {}, [], [{"owner": {}}], [{"unexpected": True}]):
            with self.subTest(payload=payload):
                session = FakeSession([FakeResponse(200, payload)])
                self.assertEqual(await self.observe(session), "UNKNOWN")
                self.assertEqual(len(session.calls), 1)

    async def test_mismatched_service_or_workspace_never_confirms_state(self):
        mismatched_service = dict(self.service, ownerId="other-owner")
        session = self.session(FakeResponse(200, mismatched_service))
        self.assertEqual(await self.observe(session), "UNKNOWN")

        session = self.session(FakeResponse(404))
        self.assertEqual(
            await self.observe(session, credential_workspace_id="workspace-other-999"),
            "UNKNOWN",
        )

    async def test_incomplete_or_changed_persisted_identity_never_confirms_absence(self):
        incomplete = dict(self.identity)
        incomplete.pop("root_dir")
        session = self.session(FakeResponse(404))
        self.assertEqual(
            await self.observe(session, previously_verified_identity=incomplete),
            "UNKNOWN",
        )

        changed = dict(self.identity, service_name="other-service")
        session = self.session(FakeResponse(404))
        self.assertEqual(
            await self.observe(session, previously_verified_identity=changed),
            "UNKNOWN",
        )

    async def test_transport_and_json_failures_are_unknown(self):
        session = FakeSession(error_at=1, error=asyncio.TimeoutError())
        self.assertEqual(await self.observe(session), "UNKNOWN")

        session = FakeSession([
            FakeResponse(200, json_error=ValueError("bad owners json")),
        ])
        self.assertEqual(await self.observe(session), "UNKNOWN")

        session = self.session(FakeResponse(200, json_error=ValueError("bad service json")))
        self.assertEqual(await self.observe(session), "UNKNOWN")

    async def test_invalid_credentials_or_service_id_fail_before_request(self):
        session = self.session(FakeResponse(404))
        self.assertEqual(await self.observe(session, api_key=" key "), "UNKNOWN")
        self.assertEqual(await self.observe(session, service_id="../other"), "UNKNOWN")
        self.assertEqual(session.calls, [])


class RenderPersistedIdentityTests(unittest.TestCase):
    def valid_payload(self):
        return {
            "render_workspace_id": "workspace-qa-123",
            "render_service_id": "srv-abc123",
            "render_service_name": "grox-qa-service",
            "render_owner_id": "workspace-qa-123",
            "render_repo": "owner/repository",
            "project_branch": "generated-projects/job-123",
            "project_repo_path": "generated_projects/job_123",
            "unrelated_order_field": "allowed",
        }

    def test_returns_complete_identity_only_from_durable_fields(self):
        identity = render_verified_identity_from_order(self.valid_payload())
        self.assertEqual(identity, {
            "workspace_id": "workspace-qa-123",
            "service_id": "srv-abc123",
            "service_name": "grox-qa-service",
            "owner_id": "workspace-qa-123",
            "repo": "owner/repository",
            "branch": "generated-projects/job-123",
            "root_dir": "generated_projects/job_123",
        })

    def test_missing_or_malformed_identity_field_fails_closed(self):
        for field in (
            "render_workspace_id", "render_service_id", "render_service_name",
            "render_owner_id", "render_repo", "project_branch", "project_repo_path",
        ):
            with self.subTest(field=field):
                payload = self.valid_payload()
                payload.pop(field)
                self.assertIsNone(render_verified_identity_from_order(payload))

        for invalid_repo in ("owner/repo/extra", "owner/../repo", "owner/re po", "owner/repo?x=1"):
            with self.subTest(invalid_repo=invalid_repo):
                payload = self.valid_payload()
                payload["render_repo"] = invalid_repo
                self.assertIsNone(render_verified_identity_from_order(payload))

    def test_workspace_owner_mismatch_and_invalid_service_id_fail_closed(self):
        payload = self.valid_payload()
        payload["render_owner_id"] = "different-workspace"
        self.assertIsNone(render_verified_identity_from_order(payload))

        payload = self.valid_payload()
        payload["render_service_id"] = "../srv-abc123"
        self.assertIsNone(render_verified_identity_from_order(payload))

    def test_recovery_hints_alone_are_not_a_verified_identity(self):
        hints = {
            "render_service_name": "grox-qa-service",
            "project_branch": "main",
            "project_repo_path": "generated_projects/qa",
        }
        self.assertIsNone(render_verified_identity_from_order(hints))


if __name__ == "__main__":
    unittest.main()
