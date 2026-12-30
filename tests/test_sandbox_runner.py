import asyncio
import unittest

from sandbox_runner import (
    run_generated_project_self_test,
    validate_sandbox_reference,
)


REPO = "owner/repo"
BRANCH = "generated-projects/order_1049_f9ffcb"
PATH = "generated_projects/order_1049_f9ffcb"
COMMIT = "a" * 40
REQUEST = "b" * 32
WORKFLOW_PATH = ".github/workflows/grox-sandbox-self-test.yml"
API = "https://api.github.com"
HEADERS = {"Authorization": "Bearer test-token"}


class FakeResponse:
    def __init__(self, status, payload=None):
        self.status = status
        self.payload = payload or {}
        if isinstance(self.payload.get("workflow_runs"), list):
            for run in self.payload["workflow_runs"]:
                if isinstance(run, dict):
                    run.setdefault("path", WORKFLOW_PATH)
        elif isinstance(self.payload, dict) and "event" in self.payload and "id" in self.payload:
            self.payload.setdefault("path", WORKFLOW_PATH)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self):
        return self.payload


class FakeSession:
    def __init__(self, post_response=None, get_responses=()):
        self.post_response = post_response or FakeResponse(204)
        self.get_responses = list(get_responses)
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return self.post_response

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        if not self.get_responses:
            raise AssertionError("Unexpected sandbox status poll.")
        return self.get_responses.pop(0)


class FakeClock:
    def __init__(self):
        self.value = 0.0

    def monotonic(self):
        return self.value

    async def sleep(self, seconds):
        self.value += seconds


class SandboxReferenceTests(unittest.TestCase):
    def test_accepts_exact_generated_project_reference(self):
        validate_sandbox_reference(REPO, BRANCH, PATH, COMMIT, REQUEST)

    def test_accepts_configured_nested_branch_prefix(self):
        validate_sandbox_reference(
            REPO,
            "team/generated-projects/order_1049_f9ffcb",
            PATH,
            COMMIT,
            REQUEST,
        )

    def test_rejects_path_traversal_and_noncanonical_paths(self):
        for path in (
            "../generated_projects/order_1049_f9ffcb",
            "generated_projects/../order_1049_f9ffcb",
            "generated_projects/order_1049_f9ffcb/main.py",
            "generated_projects/order_0_f9ffcb",
        ):
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    validate_sandbox_reference(REPO, BRANCH, path, COMMIT, REQUEST)

    def test_rejects_branch_path_mismatch(self):
        with self.assertRaises(ValueError):
            validate_sandbox_reference(
                REPO, "generated-projects/order_1048_f9ffcb", PATH, COMMIT, REQUEST
            )

    def test_rejects_invalid_commit_request_id_and_repo(self):
        invalid = (
            ("owner/repo", BRANCH, PATH, "not-a-commit", REQUEST),
            ("owner/repo", BRANCH, PATH, COMMIT, "not-a-request-id"),
            ("https://github.com/owner/repo", BRANCH, PATH, COMMIT, REQUEST),
        )
        for values in invalid:
            with self.subTest(values=values):
                with self.assertRaises(ValueError):
                    validate_sandbox_reference(*values)


class SandboxDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_dispatches_exact_commit_and_waits_for_matching_success(self):
        session = FakeSession(get_responses=[
            FakeResponse(200, {"workflow_runs": [{
                "event": "repository_dispatch",
                "name": "Grox sandbox self-test",
                "display_title": f"Grox sandbox self-test {REQUEST}",
                "head_branch": "main",
                "status": "completed",
                "conclusion": "success",
                "id": 123,
                "html_url": "https://github.com/owner/repo/actions/runs/123",
            }]}),
        ])
        result = await run_generated_project_self_test(
            session, API, HEADERS, REPO, BRANCH, PATH, COMMIT, REQUEST
        )

        self.assertTrue(result["success"])
        self.assertEqual(result["run_id"], 123)
        self.assertEqual([call[0] for call in session.calls], ["POST", "GET"])
        dispatch = session.calls[0][2]["json"]
        self.assertEqual(dispatch["event_type"], "grox_sandbox_self_test")
        self.assertEqual(dispatch["client_payload"]["project_commit"], COMMIT)
        self.assertEqual(dispatch["client_payload"]["project_path"], PATH)
        self.assertEqual(dispatch["client_payload"]["request_id"], REQUEST)
        self.assertIn("event=repository_dispatch", session.calls[1][1])

    async def test_observe_only_recovers_existing_run_without_dispatch(self):
        session = FakeSession(get_responses=[
            FakeResponse(200, {"workflow_runs": [{
                "event": "repository_dispatch",
                "name": "Grox sandbox self-test",
                "display_title": f"Grox sandbox self-test {REQUEST}",
                "head_branch": "main",
                "status": "completed",
                "conclusion": "success",
                "id": 789,
                "html_url": "https://github.com/owner/repo/actions/runs/789",
            }]}),
        ])
        result = await run_generated_project_self_test(
            session, API, HEADERS, REPO, BRANCH, PATH, COMMIT, REQUEST,
            dispatch=False,
        )

        self.assertTrue(result["success"])
        self.assertEqual(result["run_id"], 789)
        self.assertEqual([call[0] for call in session.calls], ["GET"])

    async def test_observe_only_ignores_matching_request_from_wrong_workflow_file(self):
        clock = FakeClock()
        wrong_workflow = {
            "event": "repository_dispatch",
            "name": "Grox sandbox self-test",
            "path": ".github/workflows/untrusted.yml",
            "display_title": f"Grox sandbox self-test {REQUEST}",
            "head_branch": "main",
            "status": "completed",
            "conclusion": "success",
            "id": 124,
        }
        session = FakeSession(get_responses=[
            FakeResponse(200, {"workflow_runs": [wrong_workflow]}),
        ])
        with self.assertRaises(TimeoutError):
            await run_generated_project_self_test(
                session, API, HEADERS, REPO, BRANCH, PATH, COMMIT, REQUEST,
                dispatch=False, timeout_seconds=1, poll_interval=1,
                sleep=clock.sleep, monotonic=clock.monotonic,
            )

    async def test_poll_rejects_workflow_path_change_after_identification(self):
        clock = FakeClock()
        in_progress = {
            "event": "repository_dispatch",
            "name": "Grox sandbox self-test",
            "display_title": f"Grox sandbox self-test {REQUEST}",
            "head_branch": "main",
            "status": "in_progress",
            "id": 125,
        }
        changed = dict(
            in_progress,
            path=".github/workflows/untrusted.yml",
            status="completed",
            conclusion="success",
        )
        session = FakeSession(get_responses=[
            FakeResponse(200, {"workflow_runs": [in_progress]}),
            FakeResponse(200, changed),
        ])
        with self.assertRaisesRegex(ValueError, "identity changed"):
            await run_generated_project_self_test(
                session, API, HEADERS, REPO, BRANCH, PATH, COMMIT, REQUEST,
                dispatch=False, sleep=clock.sleep, monotonic=clock.monotonic,
            )

    async def test_observe_only_does_not_dispatch_when_run_is_not_found(self):
        clock = FakeClock()
        session = FakeSession(get_responses=[
            FakeResponse(200, {"workflow_runs": []}),
        ])
        with self.assertRaises(TimeoutError):
            await run_generated_project_self_test(
                session, API, HEADERS, REPO, BRANCH, PATH, COMMIT, REQUEST,
                dispatch=False, timeout_seconds=1, poll_interval=1,
                sleep=clock.sleep, monotonic=clock.monotonic,
            )
        self.assertEqual([call[0] for call in session.calls], ["GET"])

    async def test_observe_only_finds_exact_run_on_second_page(self):
        clock = FakeClock()
        first_page = [
            {
                "event": "repository_dispatch",
                "name": "Grox sandbox self-test",
                "display_title": f"Grox sandbox self-test other-{index}",
                "head_branch": "main",
                "status": "completed",
                "conclusion": "success",
                "id": index,
            }
            for index in range(100)
        ]
        target = {
            "event": "repository_dispatch",
            "name": "Grox sandbox self-test",
            "display_title": f"Grox sandbox self-test {REQUEST}",
            "head_branch": "main",
            "status": "completed",
            "conclusion": "success",
            "id": 792,
            "html_url": "https://github.com/owner/repo/actions/runs/792",
        }
        session = FakeSession(get_responses=[
            FakeResponse(200, {"workflow_runs": first_page}),
            FakeResponse(200, {"workflow_runs": [target]}),
        ])
        result = await run_generated_project_self_test(
            session, API, HEADERS, REPO, BRANCH, PATH, COMMIT, REQUEST,
            dispatch=False, sleep=clock.sleep, monotonic=clock.monotonic,
        )
        self.assertTrue(result["success"])
        self.assertEqual(result["run_id"], 792)
        self.assertEqual(len(session.calls), 2)
        self.assertIn("page=1", session.calls[0][1])
        self.assertIn("page=2", session.calls[1][1])

    async def test_polls_identified_run_by_id_after_full_scan(self):
        clock = FakeClock()
        in_progress = {
            "event": "repository_dispatch",
            "name": "Grox sandbox self-test",
            "display_title": f"Grox sandbox self-test {REQUEST}",
            "head_branch": "main",
            "status": "in_progress",
            "id": 795,
            "html_url": "https://github.com/owner/repo/actions/runs/795",
        }
        completed = dict(
            in_progress,
            status="completed",
            conclusion="success",
        )
        session = FakeSession(get_responses=[
            FakeResponse(200, {"workflow_runs": [in_progress]}),
            FakeResponse(200, completed),
        ])

        result = await run_generated_project_self_test(
            session, API, HEADERS, REPO, BRANCH, PATH, COMMIT, REQUEST,
            dispatch=False, sleep=clock.sleep, monotonic=clock.monotonic,
        )

        self.assertTrue(result["success"])
        self.assertEqual(result["run_id"], 795)
        self.assertEqual([call[0] for call in session.calls], ["GET", "GET"])
        self.assertIn("/actions/runs/795", session.calls[1][1])

    async def test_observe_only_rejects_duplicate_request_id_on_later_page(self):
        clock = FakeClock()
        first_page = [
            {
                "event": "repository_dispatch",
                "name": "Grox sandbox self-test",
                "display_title": f"Grox sandbox self-test {REQUEST}",
                "head_branch": "main",
                "status": "completed",
                "conclusion": "success",
                "id": 793,
            }
        ] + [
            {"id": index}
            for index in range(99)
        ]
        duplicate = {
            "event": "repository_dispatch",
            "name": "Grox sandbox self-test",
            "display_title": f"Grox sandbox self-test {REQUEST}",
            "head_branch": "main",
            "status": "completed",
            "conclusion": "success",
            "id": 794,
        }
        session = FakeSession(get_responses=[
            FakeResponse(200, {"workflow_runs": first_page}),
            FakeResponse(200, {"workflow_runs": [duplicate]}),
        ])

        with self.assertRaisesRegex(ValueError, "Multiple GitHub sandbox runs"):
            await run_generated_project_self_test(
                session, API, HEADERS, REPO, BRANCH, PATH, COMMIT, REQUEST,
                dispatch=False, sleep=clock.sleep, monotonic=clock.monotonic,
            )

        self.assertEqual([call[0] for call in session.calls], ["GET", "GET"])
        self.assertIn("page=2", session.calls[1][1])

    async def test_observe_only_quarantines_matching_run_with_invalid_id(self):
        for invalid_id in (None, 0, -1, True, "123"):
            with self.subTest(run_id=invalid_id):
                session = FakeSession(get_responses=[
                    FakeResponse(200, {"workflow_runs": [{
                        "event": "repository_dispatch",
                        "name": "Grox sandbox self-test",
                        "display_title": f"Grox sandbox self-test {REQUEST}",
                        "head_branch": "main",
                        "status": "completed",
                        "conclusion": "success",
                        "id": invalid_id,
                    }]}),
                ])
                with self.assertRaisesRegex(ValueError, "valid run ID"):
                    await run_generated_project_self_test(
                        session, API, HEADERS, REPO, BRANCH, PATH, COMMIT, REQUEST,
                        dispatch=False,
                    )
                self.assertEqual([call[0] for call in session.calls], ["GET"])

    async def test_observe_only_rejects_boolean_id_during_direct_poll(self):
        clock = FakeClock()
        in_progress = {
            "event": "repository_dispatch",
            "name": "Grox sandbox self-test",
            "display_title": f"Grox sandbox self-test {REQUEST}",
            "head_branch": "main",
            "status": "in_progress",
            "id": 1,
        }
        changed = dict(in_progress, id=True, status="completed", conclusion="success")
        session = FakeSession(get_responses=[
            FakeResponse(200, {"workflow_runs": [in_progress]}),
            FakeResponse(200, changed),
        ])
        with self.assertRaisesRegex(ValueError, "identity changed"):
            await run_generated_project_self_test(
                session, API, HEADERS, REPO, BRANCH, PATH, COMMIT, REQUEST,
                dispatch=False, sleep=clock.sleep, monotonic=clock.monotonic,
            )
        self.assertEqual([call[0] for call in session.calls], ["GET", "GET"])

    async def test_observe_only_quarantines_changed_run_identity(self):
        clock = FakeClock()
        in_progress = {
            "event": "repository_dispatch",
            "name": "Grox sandbox self-test",
            "display_title": f"Grox sandbox self-test {REQUEST}",
            "head_branch": "main",
            "status": "in_progress",
            "id": 796,
        }
        changed = dict(in_progress, id=797)
        session = FakeSession(get_responses=[
            FakeResponse(200, {"workflow_runs": [in_progress]}),
            FakeResponse(200, changed),
        ])
        with self.assertRaisesRegex(ValueError, "identity changed"):
            await run_generated_project_self_test(
                session, API, HEADERS, REPO, BRANCH, PATH, COMMIT, REQUEST,
                dispatch=False, sleep=clock.sleep, monotonic=clock.monotonic,
            )
        self.assertEqual([call[0] for call in session.calls], ["GET", "GET"])

    async def test_observe_only_fails_closed_at_run_lookup_page_limit(self):
        clock = FakeClock()
        full_page = [{"id": index} for index in range(100)]
        session = FakeSession(get_responses=[
            FakeResponse(200, {"workflow_runs": full_page})
            for _ in range(20)
        ])
        with self.assertRaisesRegex(ValueError, "20-page safety limit"):
            await run_generated_project_self_test(
                session, API, HEADERS, REPO, BRANCH, PATH, COMMIT, REQUEST,
                dispatch=False, timeout_seconds=1, poll_interval=1,
                sleep=clock.sleep, monotonic=clock.monotonic,
            )
        self.assertEqual(len(session.calls), 20)
        self.assertTrue(all(call[0] == "GET" for call in session.calls))

    async def test_rejects_multiple_runs_for_same_request_id(self):
        duplicate = {
            "event": "repository_dispatch",
            "name": "Grox sandbox self-test",
            "display_title": f"Grox sandbox self-test {REQUEST}",
            "head_branch": "main",
            "status": "completed",
            "conclusion": "success",
            "id": 790,
        }
        session = FakeSession(get_responses=[
            FakeResponse(200, {"workflow_runs": [duplicate, dict(duplicate, id=791)]}),
        ])
        with self.assertRaisesRegex(ValueError, "Multiple GitHub sandbox runs"):
            await run_generated_project_self_test(
                session, API, HEADERS, REPO, BRANCH, PATH, COMMIT, REQUEST,
                dispatch=False,
            )
        self.assertEqual([call[0] for call in session.calls], ["GET"])

    async def test_ignores_other_runs_with_similar_names(self):
        clock = FakeClock()
        session = FakeSession(get_responses=[
            FakeResponse(200, {"workflow_runs": [{
                "event": "repository_dispatch",
                "name": "Grox sandbox self-test",
                "display_title": "Grox sandbox self-test another-request",
                "head_branch": "main",
                "status": "completed",
                "conclusion": "success",
            }]}),
            FakeResponse(200, {"workflow_runs": [{
                "event": "repository_dispatch",
                "name": "Grox sandbox self-test",
                "display_title": f"Grox sandbox self-test {REQUEST}",
                "head_branch": "main",
                "status": "completed",
                "conclusion": "failure",
                "id": 456,
            }]}),
        ])
        result = await run_generated_project_self_test(
            session, API, HEADERS, REPO, BRANCH, PATH, COMMIT, REQUEST,
            timeout_seconds=30, poll_interval=1,
            sleep=clock.sleep, monotonic=clock.monotonic,
        )
        self.assertFalse(result["success"])
        self.assertEqual(result["conclusion"], "failure")
        self.assertEqual(result["run_id"], 456)

    async def test_rejects_dispatch_permission_failure(self):
        session = FakeSession(post_response=FakeResponse(403))
        with self.assertRaisesRegex(RuntimeError, "Contents: write"):
            await run_generated_project_self_test(
                session, API, HEADERS, REPO, BRANCH, PATH, COMMIT, REQUEST
            )
        self.assertEqual(len(session.calls), 1)

    async def test_rejects_status_permission_failure(self):
        session = FakeSession(get_responses=[FakeResponse(403)])
        with self.assertRaisesRegex(RuntimeError, "Actions: read"):
            await run_generated_project_self_test(
                session, API, HEADERS, REPO, BRANCH, PATH, COMMIT, REQUEST
            )

    async def test_times_out_if_exact_run_never_appears(self):
        clock = FakeClock()
        session = FakeSession(get_responses=[
            FakeResponse(200, {"workflow_runs": []}),
        ])
        with self.assertRaises(TimeoutError):
            await run_generated_project_self_test(
                session, API, HEADERS, REPO, BRANCH, PATH, COMMIT, REQUEST,
                timeout_seconds=1, poll_interval=1,
                sleep=clock.sleep, monotonic=clock.monotonic,
            )




class SandboxWorkflowSupplyChainTests(unittest.TestCase):
    def test_all_repository_workflow_actions_are_pinned_to_full_commit_shas(self):
        from pathlib import Path
        import re

        workflow_dir = (
            Path(__file__).resolve().parents[1]
            / ".github"
            / "workflows"
        )
        workflow_paths = sorted(workflow_dir.glob("*.yml"))
        self.assertTrue(workflow_paths)
        action_refs = []
        for workflow_path in workflow_paths:
            workflow = workflow_path.read_text(encoding="utf-8")
            action_refs.extend(
                (workflow_path.name, action_ref)
                for action_ref in re.findall(
                    r"^\\s*uses:\\s*([^\\s]+)", workflow, re.MULTILINE
                )
            )
        self.assertTrue(action_refs)
        for workflow_name, action_ref in action_refs:
            with self.subTest(workflow=workflow_name, action=action_ref):
                self.assertRegex(action_ref, r"^[^@]+@[a-f0-9]{40}$")


if __name__ == "__main__":
    unittest.main()
