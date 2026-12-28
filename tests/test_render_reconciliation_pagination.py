import ast
import asyncio
from pathlib import Path
import unittest

from render_deploy import (
    render_recovery_identity_from_order,
    select_render_service_candidate,
)


def load_reconcile_function(namespace):
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "reconcile_render_service"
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
    exec(compile(ast.fix_missing_locations(module), str(source_path), "exec"), namespace)
    return namespace[function.name]


class FakeResponse:
    def __init__(self, body, status=200):
        self.body = body
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self):
        return self.body


class FakeSession:
    def __init__(self, pages, detail):
        self.pages = list(pages)
        self.detail = detail
        self.calls = []

    def get(self, url, *, headers, params=None):
        self.calls.append((url, params))
        if url.endswith("/services"):
            return FakeResponse(self.pages.pop(0))
        return FakeResponse(self.detail)


class RenderReconciliationPaginationTests(unittest.IsolatedAsyncioTestCase):
    def test_recovery_identity_rejects_whitespace_padded_components(self):
        valid = {
            "render_service_name": "grox-order-1",
            "project_repo_path": "generated_projects/order_1",
            "project_branch": "generated-projects/order_1",
        }
        self.assertEqual(
            render_recovery_identity_from_order(valid),
            {
                "service_name": "grox-order-1",
                "root_dir": "generated_projects/order_1",
                "branch": "generated-projects/order_1",
            },
        )
        for field in (
            "render_service_name",
            "project_repo_path",
            "project_branch",
        ):
            with self.subTest(field=field):
                padded = dict(valid)
                padded[field] = f" {padded[field]} "
                self.assertIsNone(render_recovery_identity_from_order(padded))

    def make_function(self, session):
        namespace = {
            "select_render_service_candidate": select_render_service_candidate,
            "RENDER_RECONCILIATION_MAX_PAGES": 20,
            "render_service_matches_request": lambda service, **expected: (
                service.get("id") == "srv-expected"
                and service.get("name") == expected["service_name"]
                and service.get("ownerId") == expected["owner_id"]
                and service.get("repo") == f"https://github.com/{expected['repo']}"
                and service.get("branch") == expected["branch"]
                and service.get("rootDir") == expected["root_dir"]
                and service.get("type") == "web_service"
            ),
            "normalize_render_service_response": lambda service, name: {
                "id": service["id"], "name": name, "url": "https://service.onrender.com"
            },
            "quote": lambda value, safe="": value,
        }
        return load_reconcile_function(namespace)

    async def test_finds_service_on_second_page(self):
        first_page = [
            {"cursor": f"cursor-{index}", "service": {"id": f"srv-{index}", "name": "other"}}
            for index in range(99)
        ]
        first_page.append({
            "cursor": "cursor-page-1",
            "service": {"id": "srv-other", "name": "other"},
        })
        second_page = [{
            "cursor": "cursor-page-2",
            "service": {
                "id": "srv-expected",
                "name": "grox-order-1",
            },
        }]
        detail = {
            "id": "srv-expected",
            "name": "grox-order-1",
            "ownerId": "owner-1",
            "type": "web_service",
            "repo": "https://github.com/owner/projects",
            "branch": "generated-projects/order_1",
            "rootDir": "generated_projects/order_1",
        }
        session = FakeSession([first_page, second_page], detail)
        function = self.make_function(session)

        recovered = await function(
            session, "https://api.render.com/v1", {},
            service_name="grox-order-1", owner_id="owner-1",
            repo="owner/projects", branch="generated-projects/order_1",
            root_dir="generated_projects/order_1",
        )

        self.assertEqual(recovered["id"], "srv-expected")
        self.assertEqual(session.calls[0][1]["limit"], 100)
        self.assertNotIn("cursor", session.calls[0][1])
        self.assertEqual(session.calls[1][1]["cursor"], "cursor-page-1")
        self.assertEqual(len(session.calls), 3)
        self.assertTrue(session.calls[2][0].endswith("/services/srv-expected"))

    async def test_duplicate_exact_name_across_pages_fails_closed(self):
        first_page = [
            {"cursor": f"cursor-{index}", "service": {"id": f"srv-{index}", "name": "other"}}
            for index in range(99)
        ]
        first_page.append({
            "cursor": "cursor-page-1",
            "service": {"id": "srv-expected", "name": "grox-order-1"},
        })
        second_page = [{
            "cursor": "cursor-page-2",
            "service": {"id": "srv-duplicate", "name": "grox-order-1"},
        }]
        session = FakeSession([first_page, second_page], {})
        function = self.make_function(session)

        with self.assertRaisesRegex(RuntimeError, "multiple services"):
            await function(
                session, "https://api.render.com/v1", {},
                service_name="grox-order-1", owner_id="owner-1",
                repo="owner/projects", branch="generated-projects/order_1",
                root_dir="generated_projects/order_1",
            )

        self.assertEqual(len(session.calls), 2)

    async def test_repeated_non_adjacent_cursor_fails_closed(self):
        def page(cursor, prefix):
            return [
                {
                    "cursor": f"{prefix}-{index}",
                    "service": {"id": f"srv-{prefix}-{index}", "name": "other"},
                }
                for index in range(99)
            ] + [{
                "cursor": cursor,
                "service": {"id": f"srv-{prefix}-last", "name": "other"},
            }]

        session = FakeSession(
            [
                page("cursor-a", "first"),
                page("cursor-b", "second"),
                page("cursor-a", "third"),
            ],
            {},
        )
        function = self.make_function(session)

        with self.assertRaisesRegex(RuntimeError, "repeated cursor"):
            await function(
                session, "https://api.render.com/v1", {},
                service_name="grox-order-1", owner_id="owner-1",
                repo="owner/projects", branch="generated-projects/order_1",
                root_dir="generated_projects/order_1",
            )

        self.assertEqual(len(session.calls), 3)

    async def test_reconciliation_stops_at_configured_page_limit(self):
        def page(index):
            return [
                {
                    "cursor": f"cursor-{index}-{item}",
                    "service": {"id": f"srv-{index}-{item}", "name": "other"},
                }
                for item in range(99)
            ] + [{
                "cursor": f"cursor-{index}-last",
                "service": {"id": f"srv-{index}-last", "name": "other"},
            }]

        session = FakeSession([page(1), page(2)], {})
        function = self.make_function(session)
        function.__globals__["RENDER_RECONCILIATION_MAX_PAGES"] = 2

        with self.assertRaisesRegex(RuntimeError, "safe pagination limit"):
            await function(
                session, "https://api.render.com/v1", {},
                service_name="grox-order-1", owner_id="owner-1",
                repo="owner/projects", branch="generated-projects/order_1",
                root_dir="generated_projects/order_1",
            )

        self.assertEqual(len(session.calls), 2)

    async def test_full_page_without_advancing_cursor_fails_closed(self):
        page = [
            {"service": {"id": f"srv-{index}", "name": "other"}}
            for index in range(100)
        ]
        session = FakeSession([page], {})
        function = self.make_function(session)

        with self.assertRaisesRegex(RuntimeError, "missing or repeated cursor"):
            await function(
                session, "https://api.render.com/v1", {},
                service_name="grox-order-1", owner_id="owner-1",
                repo="owner/projects", branch="generated-projects/order_1",
                root_dir="generated_projects/order_1",
            )


if __name__ == "__main__":
    unittest.main()
