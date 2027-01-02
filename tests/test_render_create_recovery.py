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
        "build_render_service_payload": lambda **kwargs: kwargs,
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

    async def test_persists_exact_identity_before_render_create_post(self):
        state = self.make_state(FakeResponse(
            status=201,
            body={
                "id": "srv_created",
                "url": "https://grox-order-2001-ab12cd.onrender.com",
                "name": "grox-order-2001-ab12cd",
            },
        ))
        function = load_deploy_function(state)
        persisted = []

        async def persist_identity(identity):
            persisted.append(identity)
            self.assertEqual(state["session"].post_calls, [])

        result = await function(
            "grox-order-2001-ab12cd",
            "generated_projects/order_2001_ab12cd",
            project_branch="generated-projects/order_2001_ab12cd",
            identity_persist_callback=persist_identity,
        )

        self.assertEqual(result["id"], "srv_created")
        self.assertEqual(len(persisted), 1)
        self.assertEqual(persisted[0], {
            "workspace_id": "owner_expected",
            "owner_id": "owner_expected",
            "repo": "owner/projects",
            "service_name": "grox-order-2001-ab12cd",
            "branch": "generated-projects/order_2001_ab12cd",
            "root_dir": "generated_projects/order_2001_ab12cd",
        })
        self.assertEqual(len(state["session"].post_calls), 1)

    async def test_identity_persistence_failure_prevents_render_create_post(self):
        state = self.make_state(FakeResponse(status=201, body=self.service()))
        function = load_deploy_function(state)

        async def fail_persist(_identity):
            raise RuntimeError("database unavailable")

        with self.assertRaises(FakeCreationError) as raised:
            await function(
                "grox-order-2001-ab12cd",
                "generated_projects/order_2001_ab12cd",
                project_branch="generated-projects/order_2001_ab12cd",
                identity_persist_callback=fail_persist,
            )

        self.assertFalse(raised.exception.creation_uncertain)
        self.assertEqual(state["session"].post_calls, [])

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


    def test_recovery_database_update_is_compare_and_set_on_full_saved_identity(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "recover_unlinked_render_services"
        )
        sql_literals = [
            node.value
            for node in ast.walk(function)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and "UPDATE grox_orders" in node.value
        ]
        self.assertEqual(len(sql_literals), 1)
        sql = sql_literals[0]
        for field in (
            "render_workspace_id", "render_owner_id", "render_repo",
            "render_service_name", "project_branch", "project_repo_path",
        ):
            with self.subTest(field=field):
                self.assertIn(f"payload->>'{field}' =", sql)
        self.assertIn("payload->>'render_service_id' = $3", sql)
        self.assertIn("status = 'INTERRUPTED'", sql)

    async def test_reconciliation_follows_cursor_and_verifies_exact_service_detail(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "reconcile_render_service"
        )
        first_page = [
            {"cursor": f"cursor-{index}", "service": {"id": f"srv-{index}", "name": "other"}}
            for index in range(100)
        ]
        second_page = [
            {"cursor": "cursor-final", "service": {
                "id": "srv_exact", "name": "grox-order-2001-ab12cd"
            }}
        ]

        class JsonResponse:
            def __init__(self, status, body):
                self.status = status
                self.body = body

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def json(self):
                return self.body

        class ReconcileSession:
            def __init__(self):
                self.calls = []
                self.pages = [first_page, second_page]

            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if url.endswith("/services"):
                    return JsonResponse(200, self.pages.pop(0))
                return JsonResponse(200, {
                    "id": "srv_exact",
                    "name": "grox-order-2001-ab12cd",
                    "ownerId": "owner_expected",
                    "repo": "owner/projects",
                    "branch": "generated-projects/order_2001_ab12cd",
                    "rootDir": "generated_projects/order_2001_ab12cd",
                    "url": "https://grox-order-2001-ab12cd.onrender.com",
                })

        session = ReconcileSession()
        identity_checks = []
        namespace = {
            "aiohttp": type("Aiohttp", (), {"ClientSession": object}),
            "quote": __import__("urllib.parse", fromlist=["quote"]).quote,
            "render_service_page_cursor": lambda page, seen=(): (
                __import__("render_deploy").render_service_page_cursor(page, seen)
            ),
            "select_render_service_candidate": lambda page, name: (
                __import__("render_deploy").select_render_service_candidate(page, name)
            ),
            "render_service_matches_request": lambda service, **expected: (
                identity_checks.append((service, expected)) or True
            ),
            "normalize_render_service_response": lambda service, name: {
                "id": service["id"], "name": name, "url": service["url"]
            },
        }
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
        exec(compile(ast.fix_missing_locations(module), str(source_path), "exec"), namespace)
        result = await namespace["reconcile_render_service"](
            session,
            "https://api.render.com/v1",
            {"Authorization": "Bearer test-key"},
            service_name="grox-order-2001-ab12cd",
            owner_id="owner_expected",
            repo="owner/projects",
            branch="generated-projects/order_2001_ab12cd",
            root_dir="generated_projects/order_2001_ab12cd",
        )

        self.assertEqual(result["id"], "srv_exact")
        self.assertEqual(len(session.calls), 3)
        self.assertEqual(session.calls[0][1]["params"]["limit"], 100)
        self.assertNotIn("cursor", session.calls[0][1]["params"])
        self.assertEqual(session.calls[1][1]["params"]["cursor"], "cursor-99")
        self.assertTrue(session.calls[2][0].endswith("/services/srv_exact"))
        self.assertEqual(len(identity_checks), 1)
        self.assertEqual(identity_checks[0][1]["owner_id"], "owner_expected")

    async def test_recovery_visits_every_page_even_when_all_early_rows_are_unresolvable(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "recover_unlinked_render_services"
        )
        fetch_calls = []

        class FakeConnection:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def fetchval(self, query):
                self_outer.assertIn("SELECT MAX(order_id)", query)
                return 205

            async def fetch(self, query, after_id, upper_id):
                fetch_calls.append((after_id, upper_id))
                self_outer.assertIn("ORDER BY order_id ASC", query)
                return [
                    {"order_id": order_id, "payload": {}}
                    for order_id in range(after_id + 1, upper_id + 1)
                ][:100]

        class FakePool:
            def acquire(self):
                return FakeConnection()

        self_outer = self
        session = FakeSession(FakeResponse(status=200, body=[{"id": "owner_expected"}]))
        namespace = {
            "aiohttp": FakeAiohttp(session),
            "asyncio": asyncio,
            "json": json,
            "db_pool": FakePool(),
            "RENDER_API_KEY": "test-render-key",
            "GITHUB_REPO": "owner/projects",
            "validate_github_repo": lambda value: value,
            "render_owner_id_from_response": lambda data: data[0]["id"],
            "render_recovery_identity_from_order": lambda payload: None,
        }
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
        exec(compile(ast.fix_missing_locations(module), str(source_path), "exec"), namespace)
        await namespace["recover_unlinked_render_services"]()

        self.assertEqual(fetch_calls, [(0, 205), (100, 205), (200, 205)])

    def test_recovery_keyset_paginates_past_permanently_unresolved_rows(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "recover_unlinked_render_services"
        )
        sql_literals = [
            node.value
            for node in ast.walk(function)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and "SELECT order_id, payload" in node.value
        ]
        self.assertEqual(len(sql_literals), 1)
        query = sql_literals[0]
        self.assertIn("order_id > $1", query)
        self.assertIn("order_id <= $2", query)
        self.assertIn("ORDER BY order_id ASC", query)
        self.assertIn("LIMIT 100", query)
        source = ast.get_source_segment(
            source_path.read_text(encoding="utf-8"), function
        )
        self.assertIn("SELECT MAX(order_id)", source)
        self.assertIn("while last_order_id < max_order_id:", source)
        self.assertIn("last_order_id = rows[-1][\"order_id\"]", source)

    def test_recovery_counts_only_exactly_one_updated_row_and_reports_cas_miss(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        source = source_path.read_text(encoding="utf-8")
        self.assertIn('if result == "UPDATE 1":', source)
        self.assertIn("discarded the stale provider observation", source)



if __name__ == "__main__":
    unittest.main()
