import ast
import asyncio
import json
import re
from pathlib import Path
import unittest


class FakeResponse:
    def __init__(self, status=200, body=None, text_body=None, enter_error=None):
        self.status = status
        self.body = body
        self.text_body = text_body
        self.enter_error = enter_error

    async def __aenter__(self):
        if self.enter_error:
            raise self.enter_error
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def text(self):
        return self.text_body if self.text_body is not None else json.dumps(self.body)


class FakeSession:
    def __init__(self, post_response=None, post_responses=None, deploy_list_payload=None):
        self.post_response = post_response
        self.post_responses = list(post_responses or [])
        self.deploy_list_payload = (
            [{"deploy": {"id": "dep_existing", "status": "build_in_progress", "commit": {"id": "a" * 40}}}]
            if deploy_list_payload is None else deploy_list_payload
        )
        self.get_calls = []
        self.post_calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def get(self, url, **kwargs):
        self.get_calls.append((url, kwargs))
        if "/deploys?" in url:
            return FakeResponse(200, body=self.deploy_list_payload)
        return FakeResponse(200, body=[{"id": "owner_expected"}])

    def post(self, url, **kwargs):
        self.post_calls.append((url, kwargs))
        if self.post_responses:
            return self.post_responses.pop(0)
        return self.post_response


class FakeAiohttp:
    class ClientTimeout:
        def __init__(self, total=None):
            self.total = total

    class ClientError(Exception):
        pass

    def __init__(self, session):
        self.session = session

    def ClientSession(self, timeout=None):
        return self.session


class FakeCreationError(Exception):
    def __init__(self, message, creation_uncertain=False):
        super().__init__(message)
        self.creation_uncertain = creation_uncertain


def load_deploy_function(state, reconciliation_result=None, reconciliation_error=None, branch_matches=True):
    async def async_branch_matches(*args):
        return branch_matches

    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "deploy_project_to_render"
    )
    module = ast.Module(
        body=[
            ast.ImportFrom(
                module="__future__",
                names=[ast.alias(name="annotations")],
                level=0,
            ),
            function,
        ],
        type_ignores=[],
    )

    async def reconcile(*args, **kwargs):
        state["reconcile_calls"].append(kwargs)
        if reconciliation_error:
            raise reconciliation_error
        return reconciliation_result

    namespace = {
        "aiohttp": state["aiohttp"],
        "asyncio": asyncio,
        "json": json,
        "re": re,
        "quote": __import__("urllib.parse", fromlist=["quote"]).quote,
        "GITHUB_REPO": "owner/projects",
        "GITHUB_BRANCH": "main",
        "GITHUB_TOKEN": "test-github-token",
        "GITHUB_API_URL": "https://api.github.com",
        "RENDER_API_KEY": "test-render-key",
        "verify_branch_commit_read_only": async_branch_matches,
        "validate_github_repo": lambda value: value,
        "render_owner_id_from_response": lambda data: data[0]["id"],
        "build_render_service_payload": lambda **kwargs: {"autoDeployTrigger": "off", **kwargs},
        "render_creation_outcome_uncertain": lambda status: status in (408, 409, 429, 500, 502, 503),
        "RenderServiceCreationError": FakeCreationError,
        "reconcile_render_service": reconcile,
        "normalize_render_service_response": lambda data, name: {
            "id": data["id"], "url": data["url"], "name": name
        },
    }
    exec(compile(ast.fix_missing_locations(module), str(source_path), "exec"), namespace)
    return namespace["deploy_project_to_render"]


class RenderCreateRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def service(self):
        return {
            "id": "srv_recovered",
            "url": "https://grox-order-2001-ab12cd.onrender.com",
            "name": "grox-order-2001-ab12cd",
        }

    def make_state(self, post_response):
        session = FakeSession(post_response)
        state = {
            "aiohttp": FakeAiohttp(session),
            "session": session,
            "reconcile_calls": [],
        }
        return state

    async def test_ambiguous_http_response_reconciles_existing_service_without_second_post(self):
        state = self.make_state(FakeResponse(
            status=500, text_body='{"error":"temporary server error"}'
        ))
        function = load_deploy_function(state, reconciliation_result=self.service())

        result = await function(
            "grox-order-2001-ab12cd",
            "generated_projects/order_2001_ab12cd",
            extra_env={"DISCORD_TOKEN": "not-a-real-token"},
            project_branch="generated-projects/order_2001_ab12cd",
            project_commit_sha="a" * 40,
        )

        self.assertEqual(result["id"], "srv_recovered")
        self.assertEqual(len(state["session"].post_calls), 1)
        self.assertEqual(len(state["reconcile_calls"]), 1)
        self.assertEqual(
            state["reconcile_calls"][0]["service_name"],
            "grox-order-2001-ab12cd",
        )

    async def test_post_timeout_reconciles_existing_service_without_retrying_create(self):
        state = self.make_state(FakeResponse(enter_error=asyncio.TimeoutError()))
        function = load_deploy_function(state, reconciliation_result=self.service())

        result = await function(
            "grox-order-2001-ab12cd",
            "generated_projects/order_2001_ab12cd",
            extra_env={"DISCORD_TOKEN": "not-a-real-token"},
            project_branch="generated-projects/order_2001_ab12cd",
            project_commit_sha="a" * 40,
        )

        self.assertEqual(result["id"], "srv_recovered")
        self.assertEqual(len(state["session"].post_calls), 1)
        self.assertEqual(len(state["reconcile_calls"]), 1)

    async def test_create_response_deploy_id_prevents_duplicate_trigger(self):
        create_body = {
            "id": "srv_initial",
            "url": "https://grox-order-2001-ab12cd.onrender.com",
            "name": "grox-order-2001-ab12cd",
            "deployId": "dep_initial",
        }
        session = FakeSession(
            post_responses=[FakeResponse(status=201, body=create_body)],
            deploy_list_payload=[],
        )
        state = {
            "aiohttp": FakeAiohttp(session),
            "session": session,
            "reconcile_calls": [],
        }
        function = load_deploy_function(state)

        result = await function(
            "grox-order-2001-ab12cd",
            "generated_projects/order_2001_ab12cd",
            extra_env={"DISCORD_TOKEN": "not-a-real-token"},
            project_branch="generated-projects/order_2001_ab12cd",
            project_commit_sha="a" * 40,
        )

        self.assertEqual(result["id"], "srv_initial")
        self.assertEqual(len(session.post_calls), 1)
        self.assertTrue(any("/deploys?limit=20" in call[0] for call in session.get_calls))

    async def test_timeout_reconciliation_triggers_exact_commit_when_no_deploy_exists(self):
        session = FakeSession(
            post_responses=[
                FakeResponse(enter_error=asyncio.TimeoutError()),
                FakeResponse(
                    status=201,
                    body={"id": "dep_exact", "commit": {"id": "a" * 40}},
                ),
            ],
            deploy_list_payload=[],
        )
        state = {
            "aiohttp": FakeAiohttp(session),
            "session": session,
            "reconcile_calls": [],
        }
        function = load_deploy_function(state, reconciliation_result=self.service())

        result = await function(
            "grox-order-2001-ab12cd",
            "generated_projects/order_2001_ab12cd",
            extra_env={"DISCORD_TOKEN": "not-a-real-token"},
            project_branch="generated-projects/order_2001_ab12cd",
            project_commit_sha="a" * 40,
        )

        self.assertEqual(result["id"], "srv_recovered")
        self.assertEqual(len(session.post_calls), 2)
        self.assertEqual(session.post_calls[1][1]["json"], {"commitId": "a" * 40})

    async def test_missing_verified_commit_sha_stops_before_render_requests(self):
        state = self.make_state(FakeResponse(status=201, body=self.service()))
        function = load_deploy_function(state)

        with self.assertRaises(FakeCreationError) as raised:
            await function(
                "grox-order-2001-ab12cd",
                "generated_projects/order_2001_ab12cd",
                extra_env={"DISCORD_TOKEN": "not-a-real-token"},
                project_branch="generated-projects/order_2001_ab12cd",
            )

        self.assertFalse(raised.exception.creation_uncertain)
        self.assertEqual(state["session"].get_calls, [])
        self.assertEqual(state["session"].post_calls, [])

    async def test_branch_moving_after_sandbox_blocks_render_creation(self):
        state = self.make_state(FakeResponse(status=201, body=self.service()))
        function = load_deploy_function(state, branch_matches=False)

        with self.assertRaises(FakeCreationError) as raised:
            await function(
                "grox-order-2001-ab12cd",
                "generated_projects/order_2001_ab12cd",
                extra_env={"DISCORD_TOKEN": "not-a-real-token"},
                project_branch="generated-projects/order_2001_ab12cd",
                project_commit_sha="a" * 40,
            )

        self.assertFalse(raised.exception.creation_uncertain)
        self.assertEqual(state["session"].get_calls, [])
        self.assertEqual(state["session"].post_calls, [])

    async def test_creates_service_without_autodeploy_and_triggers_exact_commit(self):
        create_body = {
            "id": "srv_recovered",
            "url": "https://grox-order-2001-ab12cd.onrender.com",
            "name": "grox-order-2001-ab12cd",
        }
        deploy_body = {"id": "dep_exact", "commit": {"id": "a" * 40}}
        session = FakeSession(
            post_responses=[
                FakeResponse(status=201, body=create_body),
                FakeResponse(status=202, body=deploy_body),
            ],
            deploy_list_payload=[],
        )
        state = {
            "aiohttp": FakeAiohttp(session),
            "session": session,
            "reconcile_calls": [],
        }
        function = load_deploy_function(state)

        result = await function(
            "grox-order-2001-ab12cd",
            "generated_projects/order_2001_ab12cd",
            extra_env={"DISCORD_TOKEN": "not-a-real-token"},
            project_branch="generated-projects/order_2001_ab12cd",
            project_commit_sha="a" * 40,
        )

        self.assertEqual(result["id"], "srv_recovered")
        self.assertEqual(len(session.post_calls), 2)
        create_url, create_kwargs = session.post_calls[0]
        self.assertTrue(create_url.endswith("/services"))
        self.assertEqual(create_kwargs["json"]["autoDeployTrigger"], "off")
        deploy_url, deploy_kwargs = session.post_calls[1]
        self.assertTrue(deploy_url.endswith("/services/srv_recovered/deploys"))
        self.assertEqual(deploy_kwargs["json"], {"commitId": "a" * 40})

    async def test_unresolved_ambiguous_response_fails_closed_and_does_not_retry_create(self):
        state = self.make_state(FakeResponse(
            status=503, text_body='{"error":"unavailable"}'
        ))
        function = load_deploy_function(state, reconciliation_error=RuntimeError("lookup unavailable"))

        with self.assertRaises(FakeCreationError) as raised:
            await function(
                "grox-order-2001-ab12cd",
                "generated_projects/order_2001_ab12cd",
                extra_env={"DISCORD_TOKEN": "not-a-real-token"},
                project_branch="generated-projects/order_2001_ab12cd",
                project_commit_sha="a" * 40,
            )

        self.assertTrue(raised.exception.creation_uncertain)
        self.assertEqual(len(state["session"].post_calls), 1)
        self.assertEqual(len(state["reconcile_calls"]), 1)


if __name__ == "__main__":
    unittest.main()
