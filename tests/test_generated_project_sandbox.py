import io
import json
import unittest
import zipfile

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
WORKFLOW_PATH = ".github/workflows/generated-project-sandbox.yml@main"


class FakeResponse:
    def __init__(self, status, payload):
        self.status = status
        self.payload = payload
        self.headers = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self):
        return self.payload

    async def read(self):
        return self.payload


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def get(self, url, **kwargs):
        self.requests.append(("GET", url, kwargs))
        if not self.responses:
            raise AssertionError("unexpected extra HTTP request")
        status, payload = self.responses.pop(0)
        return FakeResponse(status, payload)

    def post(self, url, **kwargs):
        self.requests.append(("POST", url, kwargs))
        if not self.responses:
            raise AssertionError("unexpected extra HTTP request")
        status, payload = self.responses.pop(0)
        return FakeResponse(status, payload)


def run(*, status="completed", conclusion="success", title=None):
    return {
        "id": 123,
        "run_attempt": 1,
        "display_title": title or f"Grox sandbox {SHA}",
        "event": "workflow_dispatch",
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
            f"https://api.github.com/repos/{repository}/actions/artifacts/789/zip"
        ),
        "workflow_run": {"id": run_id},
    }
    return artifact, content


class GeneratedProjectSandboxTests(unittest.IsolatedAsyncioTestCase):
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
                f"https://api.github.com/repos/{REPOSITORY}/actions/artifacts/456/zip"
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
        self.assertIn("actions/workflows/generated-project-sandbox.yml/runs", session.requests[0][1])
        self.assertIn("generated-projects%2Forder_2001_abcdef", session.requests[1][1])
        self.assertIn("/actions/runs/123/artifacts", session.requests[2][1])

    async def test_dispatches_exact_commit_when_no_existing_run_is_found(self):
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
                f"https://api.github.com/repos/{REPOSITORY}/actions/artifacts/456/zip"
            ),
            "workflow_run": {"id": 123},
        }
        session = FakeSession([
            (200, {"workflow_runs": []}),
            (204, {}),
            (200, {"workflow_runs": [run()]}),
            (200, {"object": {"sha": SHA}}),
            (200, {"artifacts": [artifact]}),
            (200, stream.getvalue()),
        ])
        result = await wait_for_generated_project_sandbox(
            session, "https://api.github.com", {"Authorization": "Bearer test"},
            REPOSITORY, BRANCH, SHA,
        )
        self.assertEqual(result["commit_sha"], SHA)
        dispatch = next(request for request in session.requests if request[0] == "POST")
        self.assertTrue(dispatch[1].endswith("/actions/workflows/generated-project-sandbox.yml/dispatches"))
        self.assertEqual(dispatch[2]["json"], {
            "ref": "main",
            "inputs": {
                "project_branch": BRANCH,
                "project_root": "generated_projects/order_2001_abcdef",
                "project_commit_sha": SHA,
            },
        })

    async def test_ignores_runs_for_other_sha_or_workflow(self):
        other = run(title="Grox sandbox " + "b" * 40)
        other["path"] = ".github/workflows/other.yml"
        session = FakeSession([
            (200, {"workflow_runs": [other]}),
            (204, {}),
            (200, {"workflow_runs": []}),
        ])
        ticks = iter([0.0, 1.0])
        with self.assertRaises(SandboxWaitTimeout):
            await wait_for_generated_project_sandbox(
                session, "https://api.github.com", {}, REPOSITORY, BRANCH, SHA,
                timeout_seconds=0.1, poll_interval_seconds=0.1,
                monotonic=lambda: next(ticks),
            )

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
                f"https://api.github.com/repos/{REPOSITORY}/actions/artifacts/456/zip"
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
        self.assertEqual(session.requests[0][2]["params"]["page"], "1")
        self.assertEqual(session.requests[1][2]["params"]["page"], "2")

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
        self.assertIn("/actions/runs/123/artifacts", session.requests[1][0])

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


if __name__ == "__main__":
    unittest.main()
