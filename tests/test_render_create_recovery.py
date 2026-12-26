import ast
import asyncio
import json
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
    def __init__(self, post_response):
        self.post_response = post_response
        self.get_calls = []
        self.post_calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def get(self, url, **kwargs):
        self.get_calls.append((url, kwargs))
        return FakeResponse(200, body=[{"id": "owner_expected"}])

    def post(self, url, **kwargs):
        self.post_calls.append((url, kwargs))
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


def load_deploy_function(state, reconciliation_result=None, reconciliation_error=None):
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

    from render_deploy import normalize_render_service_response

    namespace = {
        "aiohttp": state["aiohttp"],
        "asyncio": asyncio,
        "json": json,
        "quote": __import__("urllib.parse", fromlist=["quote"]).quote,
        "GITHUB_REPO": "owner/projects",
        "GITHUB_BRANCH": "main",
        "RENDER_API_KEY": "test-render-key",
        "validate_github_repo": lambda value: value,
        "render_owner_id_from_response": lambda data: data[0]["id"],
        "build_render_service_payload": lambda **kwargs: {
            **kwargs,
            "autoDeployTrigger": "off",
            "serviceDetails": {
                "plan": "free",
                "region": "frankfurt",
                "healthCheckPath": "/",
            },
        },
        "render_creation_outcome_uncertain": lambda status: status in (408, 409, 429, 500, 502, 503),
        "RenderServiceCreationError": FakeCreationError,
        "reconcile_render_service": reconcile,
        "normalize_render_service_response": normalize_render_service_response,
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
        )

        self.assertEqual(result["id"], "srv_recovered")
        self.assertEqual(len(state["session"].post_calls), 1)
        self.assertEqual(len(state["reconcile_calls"]), 1)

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
            )

        self.assertTrue(raised.exception.creation_uncertain)
        self.assertEqual(len(state["session"].post_calls), 1)
        self.assertEqual(len(state["reconcile_calls"]), 1)


    async def test_all_ambiguous_http_statuses_reconcile_once_and_never_repeat_post(self):
        for status in (408, 409, 429, 500, 502, 503):
            with self.subTest(status=status):
                state = self.make_state(FakeResponse(
                    status=status, text_body='{"error":"ambiguous"}'
                ))
                function = load_deploy_function(state, reconciliation_result=None)

                with self.assertRaises(FakeCreationError) as raised:
                    await function(
                        "grox-order-2001-ab12cd",
                        "generated_projects/order_2001_ab12cd",
                        extra_env={"DISCORD_TOKEN": "not-a-real-token"},
                        project_branch="generated-projects/order_2001_ab12cd",
                    )

                self.assertTrue(raised.exception.creation_uncertain)
                self.assertEqual(len(state["session"].post_calls), 1)
                self.assertEqual(len(state["reconcile_calls"]), 1)

    async def test_cancellation_during_create_propagates_without_reconciliation_or_retry(self):
        state = self.make_state(FakeResponse(
            enter_error=asyncio.CancelledError()
        ))
        function = load_deploy_function(state, reconciliation_result=self.service())

        with self.assertRaises(asyncio.CancelledError):
            await function(
                "grox-order-2001-ab12cd",
                "generated_projects/order_2001_ab12cd",
                extra_env={"DISCORD_TOKEN": "not-a-real-token"},
                project_branch="generated-projects/order_2001_ab12cd",
            )

        # Cancellation is not a negative provider result. The request may
        # already have been accepted; do not retry create or infer no effect.
        self.assertEqual(len(state["session"].post_calls), 1)
        self.assertEqual(state["reconcile_calls"], [])


    async def test_cancellation_after_fake_provider_acceptance_keeps_outcome_unknown(self):
        accepted = asyncio.Event()
        response_gate = asyncio.Event()
        provider_created = asyncio.Event()
        provider_tasks = []

        class AcceptedButUnacknowledgedResponse(FakeResponse):
            async def __aenter__(self):
                # The provider's server-side work is independent of the
                # client coroutine and can finish after client cancellation.
                async def finish_provider_create():
                    accepted.set()
                    await response_gate.wait()
                    provider_created.set()

                provider_tasks.append(asyncio.create_task(finish_provider_create()))
                await accepted.wait()
                await response_gate.wait()
                return self

        state = self.make_state(AcceptedButUnacknowledgedResponse(
            status=201,
            body={
                "id": "srv_provider_accepted",
                "url": "https://grox-order-2001-ab12cd.onrender.com",
            },
        ))
        function = load_deploy_function(state, reconciliation_result=None)
        task = asyncio.create_task(function(
            "grox-order-2001-ab12cd",
            "generated_projects/order_2001_ab12cd",
            extra_env={"DISCORD_TOKEN": "not-a-real-token"},
            project_branch="generated-projects/order_2001_ab12cd",
        ))

        try:
            await asyncio.wait_for(accepted.wait(), timeout=1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

            # Provider acceptance survives client cancellation. No read-back
            # or second POST is attempted by this cancelled adapter invocation.
            self.assertTrue(accepted.is_set())
            self.assertFalse(provider_created.is_set())
            self.assertEqual(len(state["session"].post_calls), 1)
            self.assertEqual(state["reconcile_calls"], [])
        finally:
            # Always release and join the independent provider task, even if
            # an assertion fails, so the test cannot leak pending tasks.
            response_gate.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, *provider_tasks, return_exceptions=True)

        # The provider continues its accepted operation after client exit.
        self.assertTrue(provider_created.is_set())


    async def test_definitive_http_rejection_does_not_run_reconciliation(self):
        state = self.make_state(FakeResponse(
            status=400, text_body='{"error":"invalid request"}'
        ))
        function = load_deploy_function(state)

        with self.assertRaises(FakeCreationError) as raised:
            await function(
                "grox-order-2001-ab12cd",
                "generated_projects/order_2001_ab12cd",
                extra_env={"DISCORD_TOKEN": "not-a-real-token"},
                project_branch="generated-projects/order_2001_ab12cd",
            )

        self.assertFalse(raised.exception.creation_uncertain)
        self.assertEqual(len(state["session"].post_calls), 1)
        self.assertEqual(state["reconcile_calls"], [])


    async def test_successful_create_response_returns_exact_service_without_reconciliation(self):
        state = self.make_state(FakeResponse(
            status=201,
            body={
                "id": "srv_created",
                "url": "https://grox-order-2001-ab12cd.onrender.com",
            },
        ))
        function = load_deploy_function(state)

        result = await function(
            "grox-order-2001-ab12cd",
            "generated_projects/order_2001_ab12cd",
            extra_env={"DISCORD_TOKEN": "not-a-real-token"},
            project_branch="generated-projects/order_2001_ab12cd",
        )

        self.assertEqual(
            result,
            {
                "id": "srv_created",
                "url": "https://grox-order-2001-ab12cd.onrender.com",
                "name": "grox-order-2001-ab12cd",
            },
        )
        self.assertEqual(len(state["session"].post_calls), 1)
        self.assertEqual(state["reconcile_calls"], [])
        self.assertEqual(
            state["session"].post_calls[0][0],
            "https://api.render.com/v1/services",
        )


    async def test_success_status_with_wrong_service_url_reconciles_without_second_post(self):
        state = self.make_state(FakeResponse(
            status=201,
            body={
                "id": "srv_untrusted_response",
                "name": "grox-order-2001-ab12cd",
                "url": "https://attacker.example",
            },
        ))
        function = load_deploy_function(state, reconciliation_result=self.service())

        result = await function(
            "grox-order-2001-ab12cd",
            "generated_projects/order_2001_ab12cd",
            extra_env={"DISCORD_TOKEN": "not-a-real-token"},
            project_branch="generated-projects/order_2001_ab12cd",
        )

        self.assertEqual(result, self.service())
        self.assertEqual(len(state["session"].post_calls), 1)
        self.assertEqual(len(state["reconcile_calls"]), 1)


    async def test_success_status_with_malformed_json_reconciles_without_second_post(self):
        state = self.make_state(FakeResponse(
            status=201,
            text_body='{"id":',
        ))
        function = load_deploy_function(state, reconciliation_result=self.service())

        result = await function(
            "grox-order-2001-ab12cd",
            "generated_projects/order_2001_ab12cd",
            extra_env={"DISCORD_TOKEN": "not-a-real-token"},
            project_branch="generated-projects/order_2001_ab12cd",
        )

        self.assertEqual(result, self.service())
        self.assertEqual(len(state["session"].post_calls), 1)
        self.assertEqual(len(state["reconcile_calls"]), 1)
        self.assertEqual(
            state["reconcile_calls"][0]["service_name"],
            "grox-order-2001-ab12cd",
        )


if __name__ == "__main__":
    unittest.main()
