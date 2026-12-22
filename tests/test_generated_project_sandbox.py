import unittest

from generated_project_sandbox import (
    SandboxBranchMoved,
    SandboxGateError,
    SandboxRunFailed,
    SandboxWaitTimeout,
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

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self):
        return self.payload


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def get(self, url, **kwargs):
        self.requests.append((url, kwargs))
        if not self.responses:
            raise AssertionError("unexpected extra HTTP request")
        status, payload = self.responses.pop(0)
        return FakeResponse(status, payload)


def run(*, status="completed", conclusion="success", title=None):
    return {
        "id": 123,
        "run_attempt": 1,
        "display_title": title or f"Grox sandbox {SHA}",
        "event": "workflow_run",
        "path": WORKFLOW_PATH,
        "status": status,
        "conclusion": conclusion,
    }


class GeneratedProjectSandboxTests(unittest.IsolatedAsyncioTestCase):
    async def test_accepts_only_exact_success_and_rechecks_branch_sha(self):
        session = FakeSession([
            (200, {"workflow_runs": [run()]}),
            (200, {"object": {"sha": SHA}}),
        ])
        result = await wait_for_generated_project_sandbox(
            session, "https://api.github.com", {"Authorization": "Bearer test"},
            REPOSITORY, BRANCH, SHA,
        )
        self.assertEqual(result, {
            "run_id": 123,
            "run_attempt": 1,
            "commit_sha": SHA,
            "conclusion": "success",
        })
        self.assertIn("actions/workflows/generated-project-sandbox.yml/runs", session.requests[0][0])
        self.assertIn("generated-projects%2Forder_2001_abcdef", session.requests[1][0])

    async def test_ignores_runs_for_other_sha_or_workflow(self):
        other = run(title="Grox sandbox " + "b" * 40)
        other["path"] = ".github/workflows/other.yml"
        session = FakeSession([(200, {"workflow_runs": [other]})])
        ticks = iter([0.0, 1.0])
        with self.assertRaises(SandboxWaitTimeout):
            await wait_for_generated_project_sandbox(
                session, "https://api.github.com", {}, REPOSITORY, BRANCH, SHA,
                timeout_seconds=0.1, poll_interval_seconds=0.1,
                monotonic=lambda: next(ticks),
            )

    async def test_rejects_failed_run(self):
        session = FakeSession([(200, {"workflow_runs": [run(conclusion="failure")]})])
        with self.assertRaises(SandboxRunFailed):
            await wait_for_generated_project_sandbox(
                session, "https://api.github.com", {}, REPOSITORY, BRANCH, SHA,
            )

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


if __name__ == "__main__":
    unittest.main()
