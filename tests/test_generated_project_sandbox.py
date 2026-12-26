import io
import json
import unittest
import zipfile
from types import SimpleNamespace

from generated_project_sandbox import (
    SandboxBranchMoved,
    SandboxGateError,
    SandboxRunFailed,
    SandboxWaitTimeout,
    fetch_generated_project_sandbox_diagnostics,
    wait_for_generated_project_sandbox,
)


SHA = "a" * 40
BRANCH = "generated-projects/order_2001_abcdef"
REPOSITORY = "owner/projects"
WORKFLOW_REPOSITORY = "artemworkdesign20260-hue/discord-bot"
PROJECT_ROOT = "generated_projects/order_2001_abcdef"
WORKFLOW_PATH = ".github/workflows/generated-project-sandbox.yml@refs/heads/main"


class FakeContent:
    def __init__(self, body):
        self.body = body

    async def iter_chunked(self, size):
        for offset in range(0, len(self.body), size):
            yield self.body[offset:offset + size]


class FakeResponse:
    def __init__(self, status, payload, headers=None):
        self.status = status
        self.payload = payload
        self.headers = dict(headers or {})
        self.content = FakeContent(payload if isinstance(payload, bytes) else b"")

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self):
        return self.payload

    async def read(self):
        return self.payload


class FakeSession:
    def __init__(self, responses, post_responses=None):
        self.responses = list(responses)
        self.post_responses = list(post_responses or [])
        self.requests = []
        self.post_requests = []

    def get(self, url, **kwargs):
        self.requests.append((url, kwargs))
        if not self.responses:
            raise AssertionError("unexpected extra HTTP request")
        item = self.responses.pop(0)
        status, payload = item[:2]
        response_headers = item[2] if len(item) > 2 else None
        return FakeResponse(status, payload, response_headers)

    def post(self, url, **kwargs):
        self.post_requests.append((url, kwargs))
        if not self.post_responses:
            raise AssertionError("unexpected workflow dispatch")
        status, payload = self.post_responses.pop(0)
        return FakeResponse(status, payload)


class FakeProviderWriter:
    def __init__(self):
        self.state = "PLANNED"
        self.result = None
        self.fail_next_observe = False
        self.calls = []

    async def plan_provider_operation(self, **kwargs):
        self.calls.append(("plan", kwargs))
        return SimpleNamespace(
            operation=SimpleNamespace(state=self.state, result=self.result)
        )

    async def authorize_provider_operation(self, **kwargs):
        self.calls.append(("authorize", kwargs))
        if self.state != "PLANNED":
            return None
        self.state = "SUBMISSION_POSSIBLE"
        return object()

    async def observe_provider_operation(self, **kwargs):
        self.calls.append(("observe", kwargs))
        if self.fail_next_observe:
            self.fail_next_observe = False
            raise TimeoutError("simulated crash before durable confirmation")
        self.state = kwargs["observation_state"]
        self.result = kwargs["evidence"]


def run(*, status="completed", conclusion="success", title=None, head_branch="main"):
    return {
        "id": 123,
        "run_attempt": 1,
        "display_title": title or f"Grox sandbox {BRANCH} {PROJECT_ROOT} {SHA}",
        "event": "workflow_dispatch",
        "head_branch": head_branch,
        "path": WORKFLOW_PATH,
        "status": status,
        "conclusion": conclusion,
    }

def diagnostic_fixture(*, commit_sha=SHA, attempt=1, run_id=123, repository=REPOSITORY):
    report = {
        "schema_version": 1,
        "repository": repository,
        "source_commit_sha": commit_sha,
        "workflow_run_id": run_id,
        "run_attempt": attempt,
        "exit_code": 1,
        "diagnostic_tail": "Traceback: ModuleNotFoundError: example",
        "truncated": False,
    }
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("diagnostic.txt", json.dumps(report))
    content = stream.getvalue()
    artifact = {
        "id": 789,
        "name": f"grox-sandbox-diagnostics-{commit_sha}-{attempt}",
        "expired": False,
        "size_in_bytes": len(content),
        "archive_download_url": (
            f"https://api.github.com/repos/{WORKFLOW_REPOSITORY}/actions/artifacts/789/zip"
        ),
        "workflow_run": {"id": run_id},
    }
    return artifact, content


class GeneratedProjectSandboxTests(unittest.IsolatedAsyncioTestCase):
    async def test_rejects_oversized_diagnostic_stream_without_content_length(self):
        artifact, content = diagnostic_fixture()
        oversized = content + b"x" * 2048
        session = FakeSession([
            (200, {"artifacts": [artifact]}),
            (200, oversized),
        ])
        with self.assertRaises(SandboxGateError):
            await fetch_generated_project_sandbox_diagnostics(
                session, "https://api.github.com", {}, REPOSITORY,
                SHA, 123, 1, max_archive_bytes=1024,
            )

    async def test_accepts_only_exact_success_and_rechecks_branch_sha(self):
        digest = "sha256:" + "b" * 64
        image_ref = f"ghcr.io/owner/grox-generated-projects@{digest}"
        evidence = {
            "schema_version": 1,
            "repository": REPOSITORY,
            "project_branch": BRANCH,
            "project_commit_sha": SHA,
            "workflow_run_id": 123,
            "run_attempt": 1,
            "image_ref": image_ref,
            "image_digest": digest,
            "platform": "linux/amd64",
            "sandbox_conclusion": "success",
        }
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("evidence.json", json.dumps(evidence))
        artifact = {
            "id": 456,
            "name": f"grox-image-evidence-{SHA}",
            "expired": False,
            "size_in_bytes": 100,
            "archive_download_url": (
                f"https://api.github.com/repos/{WORKFLOW_REPOSITORY}/actions/artifacts/456/zip"
            ),
            "workflow_run": {"id": 123},
        }
        session = FakeSession([
            (200, {"workflow_runs": [run()]}),
            (200, {"object": {"sha": SHA}}),
            (200, {"artifacts": [artifact]}),
            (200, stream.getvalue()),
        ])
        result = await wait_for_generated_project_sandbox(
            session, "https://api.github.com", {"Authorization": "Bearer test"},
            REPOSITORY, BRANCH, SHA,
        )
        self.assertEqual(result["run_id"], 123)
        self.assertEqual(result["run_attempt"], 1)
        self.assertEqual(result["commit_sha"], SHA)
        self.assertEqual(result["conclusion"], "success")
        self.assertEqual(result["image_ref"], image_ref)
        self.assertEqual(result["image_digest"], digest)
        self.assertEqual(result["artifact_id"], 456)
        self.assertIn(f"repos/{WORKFLOW_REPOSITORY}/actions/workflows/generated-project-sandbox.yml/runs", session.requests[0][0])
        self.assertIn("generated-projects%2Forder_2001_abcdef", session.requests[1][0])
        self.assertIn(f"/repos/{WORKFLOW_REPOSITORY}/actions/runs/123/artifacts", session.requests[2][0])

    async def test_ignores_runs_for_other_sha_or_workflow(self):
        other = run(title="Grox sandbox " + "b" * 40)
        other["path"] = ".github/workflows/other.yml"
        session = FakeSession([(200, {"workflow_runs": [other]})], post_responses=[(204, {})])
        ticks = iter([0.0, 1.0])
        with self.assertRaises(SandboxWaitTimeout):
            await wait_for_generated_project_sandbox(
                session, "https://api.github.com", {}, REPOSITORY, BRANCH, SHA,
                project_root=PROJECT_ROOT,
                timeout_seconds=0.1, poll_interval_seconds=0.1,
                monotonic=lambda: next(ticks),
            )
        self.assertEqual(len(session.post_requests), 1)
        self.assertIn(f"/repos/{WORKFLOW_REPOSITORY}/actions/workflows/generated-project-sandbox.yml/dispatches", session.post_requests[0][0])
        self.assertEqual(session.post_requests[0][1]["json"]["ref"], "main")
        self.assertEqual(session.post_requests[0][1]["json"]["inputs"]["project_root"], PROJECT_ROOT)

    async def test_ignores_matching_title_from_untrusted_workflow_branch(self):
        untrusted = run(head_branch="attacker-branch")
        session = FakeSession(
            [(200, {"workflow_runs": [untrusted]})],
            post_responses=[(204, {})],
        )
        ticks = iter([0.0, 1.0])
        with self.assertRaises(SandboxWaitTimeout):
            await wait_for_generated_project_sandbox(
                session,
                "https://api.github.com",
                {},
                REPOSITORY,
                BRANCH,
                SHA,
                project_root=PROJECT_ROOT,
                timeout_seconds=0.1,
                poll_interval_seconds=0.1,
                monotonic=lambda: next(ticks),
            )
        self.assertEqual(len(session.post_requests), 1)
        self.assertEqual(
            session.post_requests[0][1]["json"]["ref"],
            "main",
        )

    async def test_ignores_same_sha_dispatch_for_another_project_identity(self):
        other_identity = run(
            title=(
                "Grox sandbox generated-projects/order_9999_abcdef "
                "generated_projects/order_9999_abcdef " + SHA
            )
        )
        session = FakeSession(
            [(200, {"workflow_runs": [other_identity]})],
            post_responses=[(204, {})],
        )
        ticks = iter([0.0, 1.0])
        with self.assertRaises(SandboxWaitTimeout):
            await wait_for_generated_project_sandbox(
                session,
                "https://api.github.com",
                {},
                REPOSITORY,
                BRANCH,
                SHA,
                project_root=PROJECT_ROOT,
                timeout_seconds=0.1,
                poll_interval_seconds=0.1,
                monotonic=lambda: next(ticks),
            )
        self.assertEqual(len(session.post_requests), 1)
        self.assertEqual(session.requests[0][1]["params"]["event"], "workflow_dispatch")

    async def test_dispatch_rejection_fails_closed(self):
        session = FakeSession(
            [(200, {"workflow_runs": []})],
            post_responses=[(403, {"message": "Resource not accessible by integration"})],
        )
        with self.assertRaises(SandboxGateError):
            await wait_for_generated_project_sandbox(
                session, "https://api.github.com", {}, REPOSITORY, BRANCH, SHA,
                project_root=PROJECT_ROOT,
            )
        self.assertEqual(len(session.post_requests), 1)
        self.assertIn("/dispatches", session.post_requests[0][0])

    async def test_project_root_must_match_branch_before_network(self):
        session = FakeSession([])
        with self.assertRaises(ValueError):
            await wait_for_generated_project_sandbox(
                session, "https://api.github.com", {}, REPOSITORY, BRANCH, SHA,
                project_root="generated_projects/order_2002_abcdef",
            )
        self.assertEqual(session.requests, [])
        self.assertEqual(session.post_requests, [])

    async def test_finds_exact_sandbox_run_after_first_page(self):
        digest = "sha256:" + "b" * 64
        image_ref = f"ghcr.io/owner/grox-generated-projects@{digest}"
        evidence = {
            "schema_version": 1,
            "repository": REPOSITORY,
            "project_branch": BRANCH,
            "project_commit_sha": SHA,
            "workflow_run_id": 123,
            "run_attempt": 1,
            "image_ref": image_ref,
            "image_digest": digest,
            "platform": "linux/amd64",
            "sandbox_conclusion": "success",
        }
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("evidence.json", json.dumps(evidence))
        artifact = {
            "id": 456,
            "name": f"grox-image-evidence-{SHA}",
            "expired": False,
            "size_in_bytes": 100,
            "archive_download_url": (
                f"https://api.github.com/repos/{WORKFLOW_REPOSITORY}/actions/artifacts/456/zip"
            ),
            "workflow_run": {"id": 123},
        }
        fillers = [{"id": index} for index in range(100)]
        session = FakeSession([
            (200, {"workflow_runs": fillers}),
            (200, {"workflow_runs": [run()]}),
            (200, {"object": {"sha": SHA}}),
            (200, {"artifacts": [artifact]}),
            (200, stream.getvalue()),
        ])
        result = await wait_for_generated_project_sandbox(
            session, "https://api.github.com", {}, REPOSITORY, BRANCH, SHA,
        )
        self.assertEqual(result["run_id"], 123)
        self.assertEqual(session.requests[0][1]["params"]["page"], "1")
        self.assertEqual(session.requests[1][1]["params"]["page"], "2")

    async def test_rejects_duplicate_sandbox_run_on_later_page(self):
        first_page = [run(), *({"id": index} for index in range(99))]
        session = FakeSession([
            (200, {"workflow_runs": first_page}),
            (200, {"workflow_runs": [run()]}),
        ])
        with self.assertRaises(SandboxGateError):
            await wait_for_generated_project_sandbox(
                session, "https://api.github.com", {}, REPOSITORY, BRANCH, SHA,
            )
        self.assertEqual(len(session.requests), 2)

    async def test_failed_run_exposes_only_exact_bounded_diagnostics(self):
        artifact, archive = diagnostic_fixture()
        session = FakeSession([
            (200, {"workflow_runs": [run(conclusion="failure")]}),
            (200, {"artifacts": [artifact]}),
            (200, archive),
        ])
        with self.assertRaises(SandboxRunFailed) as raised:
            await wait_for_generated_project_sandbox(
                session, "https://api.github.com", {}, REPOSITORY, BRANCH, SHA,
            )
        self.assertEqual(
            raised.exception.diagnostics["diagnostic_tail"],
            "Traceback: ModuleNotFoundError: example",
        )
        self.assertEqual(raised.exception.diagnostics["artifact_id"], 789)
        self.assertEqual(raised.exception.run_id, 123)
        self.assertEqual(raised.exception.run_attempt, 1)
        self.assertEqual(len(session.requests), 3)
        self.assertIn(f"/repos/{WORKFLOW_REPOSITORY}/actions/runs/123/artifacts", session.requests[1][0])

    async def test_rejects_boolean_diagnostic_run_identity_fields(self):
        for field, value in (
            ("schema_version", True),
            ("workflow_run_id", True),
            ("run_attempt", True),
        ):
            artifact, archive_bytes = diagnostic_fixture()
            with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
                report = json.loads(archive.read("diagnostic.txt"))
            report[field] = value
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("diagnostic.txt", json.dumps(report))
            session = FakeSession([
                (200, {"artifacts": [artifact]}),
                (200, stream.getvalue()),
            ])
            with self.subTest(field=field), self.assertRaises(SandboxGateError):
                await fetch_generated_project_sandbox_diagnostics(
                    session, "https://api.github.com", {}, REPOSITORY, SHA, 123, 1,
                )
            self.assertEqual(len(session.requests), 2)

    async def test_rejects_malformed_diagnostic_download_authorities(self):
        trusted_path = f"/repos/{WORKFLOW_REPOSITORY}/actions/artifacts/789/zip"
        untrusted_urls = (
            f"https://api.github.com:444{trusted_path}",
            f"https://api.github.com:invalid{trusted_path}",
            "https://[::1" + trusted_path,
            f"https://user@api.github.com{trusted_path}",
        )
        for download_url in untrusted_urls:
            artifact, _archive = diagnostic_fixture()
            artifact["archive_download_url"] = download_url
            session = FakeSession([(200, {"artifacts": [artifact]})])
            with self.subTest(download_url=download_url):
                with self.assertRaises(SandboxGateError):
                    await fetch_generated_project_sandbox_diagnostics(
                        session, "https://api.github.com", {}, REPOSITORY, SHA, 123, 1,
                    )
                self.assertEqual(len(session.requests), 1)

    async def test_artifact_redirect_uses_trusted_blob_host_without_github_auth(self):
        artifact, archive = diagnostic_fixture()
        blob_url = "https://storageaccount.blob.core.windows.net/container/archive?sig=secret"
        session = FakeSession([
            (200, {"artifacts": [artifact]}),
            (302, b"", {"Location": blob_url}),
            (200, archive),
        ])
        result = await fetch_generated_project_sandbox_diagnostics(
            session, "https://api.github.com", {"Authorization": "Bearer secret"},
            REPOSITORY, SHA, 123, 1,
        )
        self.assertEqual(result["artifact_id"], 789)
        self.assertEqual(session.requests[1][1]["headers"], {"Authorization": "Bearer secret"})
        self.assertEqual(session.requests[2][1]["headers"], {})
        self.assertFalse(session.requests[1][1]["allow_redirects"])
        self.assertFalse(session.requests[2][1]["allow_redirects"])

    async def test_rejects_untrusted_artifact_redirect_without_following_it(self):
        artifact, _archive = diagnostic_fixture()
        untrusted_locations = (
            "https://attacker.example/archive.zip",
            "http://storageaccount.blob.core.windows.net/archive.zip",
            "https://storageaccount.blob.core.windows.net.evil.example/archive.zip",
            "https://user@storageaccount.blob.core.windows.net/archive.zip",
            "https://storageaccount.blob.core.windows.net:444/archive.zip",
            "//storageaccount.blob.core.windows.net/archive.zip",
        )
        for location in untrusted_locations:
            session = FakeSession([
                (200, {"artifacts": [artifact]}),
                (302, b"", {"Location": location}),
            ])
            with self.subTest(location=location), self.assertRaises(SandboxGateError):
                await fetch_generated_project_sandbox_diagnostics(
                    session, "https://api.github.com", {"Authorization": "Bearer secret"},
                    REPOSITORY, SHA, 123, 1,
                )
            self.assertEqual(len(session.requests), 2)

    async def test_rejects_artifact_redirect_loop_after_bounded_hops(self):
        artifact, _archive = diagnostic_fixture()
        location = "https://storageaccount.blob.core.windows.net/archive.zip"
        session = FakeSession(
            [(200, {"artifacts": [artifact]})]
            + [(302, b"", {"Location": location})] * 4
        )
        with self.assertRaises(SandboxGateError):
            await fetch_generated_project_sandbox_diagnostics(
                session, "https://api.github.com", {"Authorization": "Bearer secret"},
                REPOSITORY, SHA, 123, 1,
            )
        self.assertEqual(len(session.requests), 5)

    async def test_failed_run_does_not_accept_diagnostics_for_another_attempt(self):
        artifact, archive = diagnostic_fixture(attempt=2)
        session = FakeSession([
            (200, {"workflow_runs": [run(conclusion="failure")]}),
            (200, {"artifacts": [artifact]}),
        ])
        with self.assertRaises(SandboxRunFailed) as raised:
            await wait_for_generated_project_sandbox(
                session, "https://api.github.com", {}, REPOSITORY, BRANCH, SHA,
            )
        self.assertIsNone(raised.exception.diagnostics)
        self.assertEqual(len(session.requests), 2)

    async def test_rejects_ambiguous_duplicate_runs(self):
        session = FakeSession([(200, {"workflow_runs": [run(), run()]})])
        with self.assertRaises(SandboxGateError):
            await wait_for_generated_project_sandbox(
                session, "https://api.github.com", {}, REPOSITORY, BRANCH, SHA,
            )

    async def test_rejects_branch_that_moved_after_sandbox(self):
        session = FakeSession([
            (200, {"workflow_runs": [run()]}),
            (200, {"object": {"sha": "b" * 40}}),
        ])
        with self.assertRaises(SandboxBranchMoved):
            await wait_for_generated_project_sandbox(
                session, "https://api.github.com", {}, REPOSITORY, BRANCH, SHA,
            )

    async def test_rejects_unavailable_workflow_endpoint(self):
        session = FakeSession([(404, {})])
        with self.assertRaises(SandboxGateError):
            await wait_for_generated_project_sandbox(
                session, "https://api.github.com", {}, REPOSITORY, BRANCH, SHA,
            )

    async def test_validates_project_identity_before_network(self):
        session = FakeSession([])
        with self.assertRaises(ValueError):
            await wait_for_generated_project_sandbox(
                session, "https://api.github.com", {}, REPOSITORY, "main", SHA,
            )
        self.assertEqual(session.requests, [])

    async def test_successful_sandbox_without_image_artifact_is_not_authorized(self):
        session = FakeSession([
            (200, {"workflow_runs": [run()]}),
            (200, {"object": {"sha": SHA}}),
            (200, {"artifacts": []}),
        ])
        with self.assertRaises(SandboxGateError):
            await wait_for_generated_project_sandbox(
                session, "https://api.github.com", {}, REPOSITORY, BRANCH, SHA,
            )


    async def test_dispatch_restart_reconciles_exact_run_without_second_post(self):
        writer = FakeProviderWriter()
        writer.fail_next_observe = True
        first_session = FakeSession(
            [(200, {"workflow_runs": []})],
            post_responses=[(204, {})],
        )
        with self.assertRaises(TimeoutError):
            await wait_for_generated_project_sandbox(
                first_session,
                "https://api.github.com",
                {},
                REPOSITORY,
                BRANCH,
                SHA,
                project_root=PROJECT_ROOT,
                provider_operation_writer=writer,
                order_id=41,
            )
        self.assertEqual(writer.state, "SUBMISSION_POSSIBLE")
        self.assertEqual(len(first_session.post_requests), 1)

        # The provider accepted the first dispatch, but the worker died before
        # recording CONFIRMED. On restart, the fenced runtime must discover the
        # exact run and continue polling without another POST.
        second_session = FakeSession([
            (200, {"workflow_runs": []}),
            (200, {"workflow_runs": [run(status="in_progress")]}),
            (200, {"workflow_runs": [run(status="in_progress")]}),
        ])
        ticks = iter([0.0, 0.0, 0.0, 1.0])
        with self.assertRaises(SandboxWaitTimeout):
            await wait_for_generated_project_sandbox(
                second_session,
                "https://api.github.com",
                {},
                REPOSITORY,
                BRANCH,
                SHA,
                project_root=PROJECT_ROOT,
                provider_operation_writer=writer,
                order_id=41,
                timeout_seconds=0.1,
                poll_interval_seconds=0.1,
                monotonic=lambda: next(ticks),
            )
        self.assertEqual(writer.state, "CONFIRMED")
        self.assertEqual(writer.result["run_id"], 123)
        self.assertEqual(second_session.post_requests, [])
        self.assertEqual(
            [name for name, _ in writer.calls],
            ["plan", "authorize", "observe", "plan", "observe"],
        )


    async def test_lease_loss_before_dispatch_never_sends_or_reconciles_workflow(self):
        from order_lease_persistence import OrderLeaseOwnershipLost

        class LeaseLostWriter(FakeProviderWriter):
            async def authorize_provider_operation(self, **kwargs):
                self.calls.append(("authorize", kwargs))
                raise OrderLeaseOwnershipLost("lease expired before workflow dispatch")

        writer = LeaseLostWriter()
        session = FakeSession([])
        with self.assertRaises(OrderLeaseOwnershipLost):
            await wait_for_generated_project_sandbox(
                session,
                "https://api.github.com",
                {},
                REPOSITORY,
                BRANCH,
                SHA,
                project_root=PROJECT_ROOT,
                provider_operation_writer=writer,
                order_id=41,
            )

        self.assertEqual([name for name, _ in writer.calls], ["plan", "authorize"])
        self.assertEqual(session.post_requests, [])
        self.assertEqual(session.requests, [])


if __name__ == "__main__":
    unittest.main()
