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
        "render_image_service_matches_request": lambda service, **expected: (
            isinstance(service, dict)
            and service.get("id") == "srv_exact"
            and service.get("name") == expected["service_name"]
            and service.get("ownerId") == expected["owner_id"]
            and service.get("type") == "web_service"
            and service.get("imagePath") == expected["image_ref"]
            and isinstance(service.get("registryCredential"), dict)
            and service["registryCredential"].get("id") == expected["registry_credential_id"]
            and isinstance(service.get("serviceDetails"), dict)
            and service["serviceDetails"].get("runtime") == "image"
            and service["serviceDetails"].get("plan") == expected["plan"]
            and service["serviceDetails"].get("region") == expected["region"]
            and service["serviceDetails"].get("healthCheckPath") == expected["health_check_path"]
            and service.get("autoDeployTrigger") == expected["auto_deploy_trigger"]
        ),
        "render_environment_matches_fingerprints": lambda env_vars, expected: (
            isinstance(env_vars, list)
            and isinstance(expected, dict)
            and {
                item["envVar"]["key"]: __import__("hashlib").sha256(
                    item["envVar"]["value"].encode("utf-8")
                ).hexdigest()
                for item in env_vars
                if isinstance(item, dict)
                and isinstance(item.get("envVar"), dict)
                and isinstance(item["envVar"].get("key"), str)
                and isinstance(item["envVar"].get("value"), str)
            } == expected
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
            "plan": "free",
            "region": "frankfurt",
            "health_check_path": "/",
            "auto_deploy_trigger": "off",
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
            "autoDeployTrigger": "off",
            "serviceDetails": {
                "runtime": "image",
                "plan": "free",
                "region": "frankfurt",
                "healthCheckPath": "/",
            },
        }

    def test_returns_none_when_no_exact_name_is_listed(self):
        function = load_reconcile_function()
        session = FakeSession([(200, [{"id": "srv_other", "name": "different"}])])

        result = asyncio.run(function(
            session, "https://api.render.com/v1", {}, **self.expected()
        ))

        self.assertIsNone(result)
        self.assertEqual(len(session.calls), 1)
        self.assertTrue(session.calls[0][0].endswith("/services"))

    def test_fetches_details_and_returns_only_exact_identity_match(self):
        function = load_reconcile_function()
        service = self.service()
        service.update({
            "imagePath": "ghcr.io/owner/grox-generated-projects@sha256:" + "a" * 64,
            "registryCredential": {"id": "credential", "name": "GHCR"},
            "autoDeployTrigger": "off",
            "serviceDetails": {
                "runtime": "image",
                "plan": "free",
                "region": "frankfurt",
                "healthCheckPath": "/",
            },
        })
        session = FakeSession([
            (200, [{"id": "srv_exact", "name": service["name"]}]),
            (200, service),
            (200, [{"envVar": {"key": "DISCORD_TOKEN", "value": "token"}}]),
        ])

        result = asyncio.run(function(
            session, "https://api.render.com/v1", {},
            **self.expected(),
            image_ref="ghcr.io/owner/grox-generated-projects@sha256:" + "a" * 64,
            registry_credential_id="credential",
            expected_env_fingerprints={
                "DISCORD_TOKEN": __import__("hashlib").sha256(b"token").hexdigest(),
            },
        ))

        self.assertEqual(result["id"], "srv_exact")
        self.assertEqual(result["url"], service["url"])
        self.assertEqual(len(session.calls), 3)
        self.assertTrue(session.calls[1][0].endswith("/services/srv_exact"))
        self.assertTrue(session.calls[2][0].endswith("/services/srv_exact/env-vars"))

    def test_rejects_candidate_whose_full_deployment_identity_differs(self):
        function = load_reconcile_function()
        service = self.service()
        service["rootDir"] = "generated_projects/someone_else"
        session = FakeSession([
            (200, [{"id": "srv_exact", "name": service["name"]}]),
            (200, service),
        ])

        with self.assertRaisesRegex(RuntimeError, "complete deployment identity"):
            asyncio.run(function(
                session, "https://api.render.com/v1", {}, **self.expected()
            ))

    def test_rejects_image_recovery_when_environment_differs(self):
        function = load_reconcile_function()
        service = self.service()
        service.update({
            "imagePath": "ghcr.io/owner/grox-generated-projects@sha256:" + "a" * 64,
            "registryCredential": {"id": "credential", "name": "GHCR"},
            "autoDeployTrigger": "off",
            "serviceDetails": {
                "runtime": "image",
                "plan": "free",
                "region": "frankfurt",
                "healthCheckPath": "/",
            },
        })
        session = FakeSession([
            (200, [{"id": "srv_exact", "name": service["name"]}]),
            (200, service),
            (200, [{"envVar": {"key": "DISCORD_TOKEN", "value": "different-token"}}]),
        ])
        with self.assertRaisesRegex(RuntimeError, "exact environment fingerprint"):
            asyncio.run(function(
                session, "https://api.render.com/v1", {},
                **self.expected(),
                image_ref=service["imagePath"],
                registry_credential_id="credential",
                expected_env_fingerprints={
                    "DISCORD_TOKEN": __import__("hashlib").sha256(b"expected-token").hexdigest(),
                },
            ))
        self.assertEqual(len(session.calls), 3)
        self.assertTrue(session.calls[2][0].endswith("/services/srv_exact/env-vars"))

    def test_rejects_multiple_exact_name_candidates(self):
        function = load_reconcile_function()
        session = FakeSession([(
            200,
            [
                {"id": "srv_one", "name": self.expected()["service_name"]},
                {"id": "srv_two", "name": self.expected()["service_name"]},
            ],
        )])

        with self.assertRaises(RuntimeError):
            asyncio.run(function(
                session, "https://api.render.com/v1", {}, **self.expected()
            ))

        self.assertEqual(len(session.calls), 1)

    def test_service_pagination_stops_at_safe_page_limit(self):
        function = load_reconcile_function()
        pages = []
        for page_number in range(100):
            page = [
                {
                    "service": {
                        "id": f"srv_other_{page_number}_{index}",
                        "name": f"other-{page_number}-{index}",
                    },
                    "cursor": f"cursor-{page_number}-{index}",
                }
                for index in range(100)
            ]
            page[-1]["cursor"] = f"page-cursor-{page_number + 1}"
            pages.append((200, page))
        session = FakeSession(pages)

        with self.assertRaisesRegex(RuntimeError, "safe 100-page limit"):
            asyncio.run(function(
                session, "https://api.render.com/v1", {}, **self.expected()
            ))

        self.assertEqual(len(session.calls), 100)

    def test_paginates_service_list_before_selecting_exact_candidate(self):
        function = load_reconcile_function()
        service = self.service()
        first_page = [
            {
                "service": {"id": f"srv_other_{index}", "name": f"other-{index}"},
                "cursor": f"service-cursor-{index}",
            }
            for index in range(100)
        ]
        first_page[-1]["cursor"] = "service-page-two"
        second_page = [{"service": service, "cursor": "service-page-three"}]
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
        self.assertEqual(
            session.calls[1][1]["params"]["cursor"],
            "service-page-two",
        )

    def test_paginates_all_environment_variables_before_fingerprint_match(self):
        function = load_reconcile_function()
        service = self.service()
        service.update({
            "imagePath": "ghcr.io/owner/grox-generated-projects@sha256:" + "a" * 64,
            "registryCredential": {"id": "credential", "name": "GHCR"},
            "autoDeployTrigger": "off",
            "serviceDetails": {
                "runtime": "image",
                "plan": "free",
                "region": "frankfurt",
                "healthCheckPath": "/",
            },
        })
        first_env_page = []
        expected = {}
        for index in range(100):
            key = f"ENV_{index}"
            value = f"value-{index}"
            first_env_page.append({
                "envVar": {"key": key, "value": value},
                "cursor": f"env-cursor-{index}",
            })
            expected[key] = __import__("hashlib").sha256(value.encode()).hexdigest()
        first_env_page[-1]["cursor"] = "env-page-two"
        extra_key, extra_value = "UNEXPECTED_EXTRA", "must-not-be-ignored"
        second_env_page = [{
            "envVar": {"key": extra_key, "value": extra_value},
            "cursor": "env-page-three",
        }]
        session = FakeSession([
            (200, [{"service": {"id": "srv_exact", "name": service["name"]}, "cursor": "services-page"}]),
            (200, service),
            (200, first_env_page),
            (200, second_env_page),
        ])

        with self.assertRaisesRegex(RuntimeError, "exact environment fingerprint"):
            asyncio.run(function(
                session, "https://api.render.com/v1", {}, **self.expected(),
                image_ref=service["imagePath"],
                registry_credential_id="credential",
                expected_env_fingerprints=expected,
            ))

        self.assertEqual(len(session.calls), 4)
        self.assertEqual(
            session.calls[3][1]["params"]["cursor"],
            "env-page-two",
        )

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
