import ast
import asyncio
from pathlib import Path
import unittest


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
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return FakeResponse(*self.responses.pop(0))


def load_reconcile_function():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "reconcile_render_service"
    )
    render_source_path = source_path.with_name("render_deploy.py")
    render_tree = ast.parse(render_source_path.read_text(encoding="utf-8"))
    page_cursor_helper = next(
        node for node in render_tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "render_service_page_cursor"
    )
    module = ast.Module(
        body=[
            ast.ImportFrom(
                module="__future__",
                names=[ast.alias(name="annotations")],
                level=0,
            ),
            page_cursor_helper,
            function,
        ],
        type_ignores=[],
    )
    namespace = {
        "select_render_service_candidate": lambda items, name: (
            (_ for _ in ()).throw(RuntimeError(
                "Render reconciliation found multiple services with the same exact name."
            ))
            if sum(
                1 for item in items
                if isinstance(item, dict)
                and isinstance(item.get("service", item), dict)
                and item.get("service", item).get("name") == name
            ) > 1
            else next((
                item.get("service", item) for item in items
                if isinstance(item, dict)
                and isinstance(item.get("service", item), dict)
                and item.get("service", item).get("name") == name
            ), None)
        ),
        "render_service_matches_request": lambda service, **expected: (
            service.get("id") == "srv_exact"
            and service.get("name") == expected["service_name"]
            and service.get("ownerId") == expected["owner_id"]
            and service.get("type") == "web_service"
            and service.get("repo") == "https://github.com/owner/projects.git"
            and service.get("branch") == expected["branch"]
            and service.get("rootDir") == expected["root_dir"]
        ),
        "normalize_render_service_response": lambda service, name: {
            "id": service["id"], "name": service.get("name", name),
            "url": service.get("url"),
        },
        "quote": __import__("urllib.parse", fromlist=["quote"]).quote,
    }
    exec(compile(ast.fix_missing_locations(module), str(source_path), "exec"), namespace)
    return namespace["reconcile_render_service"]


class RenderReconciliationFlowTests(unittest.TestCase):
    def expected(self):
        return {
            "service_name": "grox-order-2001-ab12cd",
            "owner_id": "owner_123",
            "repo": "owner/projects",
            "branch": "generated-projects/order_2001_ab12cd",
            "root_dir": "generated_projects/order_2001_ab12cd",
        }

    def service(self):
        return {
            "id": "srv_exact",
            "name": "grox-order-2001-ab12cd",
            "ownerId": "owner_123",
            "type": "web_service",
            "repo": "https://github.com/owner/projects.git",
            "branch": "generated-projects/order_2001_ab12cd",
            "rootDir": "generated_projects/order_2001_ab12cd",
            "url": "https://grox-order-2001-ab12cd.onrender.com",
        }

    def test_returns_none_when_no_exact_name_is_listed(self):
        function = load_reconcile_function()
        session = FakeSession([(200, [{"cursor": "cursor-other", "service": {"id": "srv_other", "name": "different"}}])])

        result = asyncio.run(function(
            session, "https://api.render.com/v1", {}, **self.expected()
        ))

        self.assertIsNone(result)
        self.assertEqual(len(session.calls), 1)
        self.assertTrue(session.calls[0][0].endswith("/services"))

    def test_fetches_details_and_returns_only_exact_identity_match(self):
        function = load_reconcile_function()
        service = self.service()
        session = FakeSession([
            (200, [{"cursor": "cursor-exact", "service": {"id": "srv_exact", "name": service["name"]}}]),
            (200, service),
        ])

        result = asyncio.run(function(
            session, "https://api.render.com/v1", {}, **self.expected()
        ))

        self.assertEqual(result["id"], "srv_exact")
        self.assertEqual(result["url"], service["url"])
        self.assertEqual(len(session.calls), 2)
        self.assertTrue(session.calls[1][0].endswith("/services/srv_exact"))

    def test_finds_exact_service_on_second_cursor_page(self):
        function = load_reconcile_function()
        service = self.service()
        first_page = [
            {"cursor": f"cursor-{index}", "service": {
                "id": f"srv-{index}", "name": f"other-service-{index}"
            }}
            for index in range(100)
        ]
        second_page = [{
            "cursor": "cursor-target",
            "service": {"id": "srv_exact", "name": service["name"]},
        }]
        session = FakeSession([
            (200, first_page),
            (200, second_page),
            (200, service),
        ])

        result = asyncio.run(function(
            session, "https://api.render.com/v1", {}, **self.expected()
        ))

        self.assertEqual(result["id"], "srv_exact")
        self.assertEqual(len(session.calls), 3)
        self.assertEqual(session.calls[1][1]["params"]["cursor"], "cursor-99")

    def test_rejects_candidate_whose_full_deployment_identity_differs(self):
        function = load_reconcile_function()
        service = self.service()
        service["rootDir"] = "generated_projects/someone_else"
        session = FakeSession([
            (200, [{"cursor": "cursor-exact", "service": {"id": "srv_exact", "name": service["name"]}}]),
            (200, service),
        ])

        with self.assertRaisesRegex(RuntimeError, "complete deployment identity"):
            asyncio.run(function(
                session, "https://api.render.com/v1", {}, **self.expected()
            ))

    def test_rejects_multiple_exact_name_candidates(self):
        function = load_reconcile_function()
        session = FakeSession([(
            200,
            [
                {"cursor": "cursor-one", "service": {"id": "srv_one", "name": self.expected()["service_name"]}},
                {"cursor": "cursor-two", "service": {"id": "srv_two", "name": self.expected()["service_name"]}},
            ],
        )])

        with self.assertRaises(RuntimeError):
            asyncio.run(function(
                session, "https://api.render.com/v1", {}, **self.expected()
            ))

        self.assertEqual(len(session.calls), 1)

    def test_rejects_non_200_list_response_without_fetching_details(self):
        function = load_reconcile_function()
        session = FakeSession([(503, {"error": "unavailable"})])

        with self.assertRaisesRegex(RuntimeError, "list returned HTTP 503"):
            asyncio.run(function(
                session, "https://api.render.com/v1", {}, **self.expected()
            ))

        self.assertEqual(len(session.calls), 1)


if __name__ == "__main__":
    unittest.main()
