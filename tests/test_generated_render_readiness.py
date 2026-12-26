import ast
import json
from pathlib import Path
import unittest
from urllib.parse import quote


class FakeLoop:
    def __init__(self):
        self.now = 0.0

    def time(self):
        return self.now


class FakeAsyncio:
    TimeoutError = TimeoutError

    def __init__(self):
        self.loop = FakeLoop()

    def get_running_loop(self):
        return self.loop

    async def sleep(self, seconds):
        self.loop.now += seconds


class FakeResponse:
    def __init__(self, status=200, payload=None, body=None):
        self.status = status
        self.payload = payload
        self.body = body

    async def json(self, content_type=None):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload

    async def text(self):
        if self.body is not None:
            return self.body
        return json.dumps(self.payload)


class FakeRequest:
    def __init__(self, response):
        self.response = response

    async def __aenter__(self):
        return self.response

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if not self.responses:
            raise AssertionError("Unexpected HTTP request: " + url)
        return FakeRequest(self.responses.pop(0))


class FakeAiohttp:
    class ClientError(Exception):
        pass

    class ClientTimeout:
        def __init__(self, total=None):
            self.total = total

    def __init__(self, responses):
        self.session = FakeSession(responses)

    def ClientSession(self, timeout=None):
        return self.session


def load_readiness_function(responses):
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "wait_for_generated_service_ready"
    )
    module = ast.Module(
        body=[ast.ImportFrom(
            module="__future__",
            names=[ast.alias(name="annotations")],
            level=0,
        ), function],
        type_ignores=[],
    )
    fake_asyncio = FakeAsyncio()
    fake_aiohttp = FakeAiohttp(responses)
    notifications = []

    async def notify(_thread, message):
        notifications.append(message)

    namespace = {
        "asyncio": fake_asyncio,
        "aiohttp": fake_aiohttp,
        "json": json,
        "re": __import__("re"),
        "quote": quote,
        "RENDER_API_KEY": "test-render-key",
        "BOT2_DEPLOY_WAIT_SECONDS": 1,
        "BOT2_HEALTH_POLL_INTERVAL": 1,
        "notify_order_progress": notify,
    }
    module = ast.fix_missing_locations(module)
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace, fake_aiohttp, notifications


def deploy_response(
    status="live", http_status=200, commit_sha="a" * 40,
    include_commit=True, image_ref=None, image_digest=None,
    deploy_id="dep_expected",
):
    deploy = {"id": deploy_id, "status": status}
    if include_commit and commit_sha is not None:
        deploy["commit"] = {"id": commit_sha}
    if image_ref is not None or image_digest is not None:
        deploy["image"] = {"ref": image_ref, "sha": image_digest}
    return FakeResponse(
        status=http_status,
        payload=[{"deploy": deploy}],
    )


def health_response(payload, http_status=200):
    return FakeResponse(status=http_status, payload=payload)


class GeneratedRenderReadinessTests(unittest.TestCase):
    def run_readiness(
        self, responses, expected_bot_id=None, expected_commit_sha="a" * 40,
        expected_image_ref=None, expected_image_digest=None,
    ):
        responses = list(responses)
        if responses and isinstance(responses[-1], FakeResponse):
            final_payload = responses[-1].payload
            if (
                isinstance(final_payload, dict)
                and final_payload.get("status") == "ok"
                and final_payload.get("discord_ready") is True
                and final_payload.get("bot_id") == 123456789012345678
                and isinstance(final_payload.get("guild_count"), int)
                and final_payload.get("guild_count") > 0
            ):
                if expected_commit_sha is not None:
                    responses.append(deploy_response("live", commit_sha=expected_commit_sha))
                else:
                    responses.append(deploy_response(
                        "live", include_commit=False,
                        image_ref=expected_image_ref, image_digest=expected_image_digest,
                    ))
        namespace, aiohttp, notifications = load_readiness_function(responses)
        result = __import__("asyncio").run(
            namespace["wait_for_generated_service_ready"](
                "https://generated.example.onrender.com",
                object(),
                service_id="srv_test_123",
                require_discord_ready=True,
                expected_bot_id=expected_bot_id,
                expected_commit_sha=expected_commit_sha,
                expected_image_ref=expected_image_ref,
                expected_image_digest=expected_image_digest,
            )
        )
        return result, aiohttp.session.calls, notifications

    def test_requires_live_deploy_and_confirmed_discord_gateway(self):
        result, calls, notifications = self.run_readiness([
            deploy_response("live"),
            health_response({
                "status": "ok",
                "discord_ready": True,
                "bot_id": 123456789012345678,
                "guild_count": 1,
            }),
        ])

        self.assertTrue(result)
        self.assertEqual(len(calls), 3)
        self.assertIn("Gateway готовий", notifications[-1])

    def test_health_endpoint_redirect_is_not_followed_or_accepted(self):
        healthy_payload = {
            "status": "ok",
            "discord_ready": True,
            "bot_id": 123456789012345678,
            "guild_count": 1,
        }
        result, calls, notifications = self.run_readiness([
            deploy_response("live"),
            health_response(healthy_payload, http_status=302),
        ])

        self.assertFalse(result)
        self.assertEqual(len(calls), 2)
        self.assertIs(calls[1][1].get("allow_redirects"), False)
        self.assertNotIn("Gateway готовий", notifications[-1])

    def test_accepts_image_backed_deploy_with_exact_ref_and_digest(self):
        image_ref = "ghcr.io/owner/grox-generated-projects@sha256:" + "b" * 64
        image_digest = "sha256:" + "b" * 64
        result, calls, notifications = self.run_readiness([
            deploy_response(
                "live", include_commit=False,
                image_ref=image_ref, image_digest=image_digest,
            ),
            health_response({
                "status": "ok",
                "discord_ready": True,
                "bot_id": 123456789012345678,
                "guild_count": 1,
            }),
        ], expected_commit_sha=None, expected_image_ref=image_ref,
           expected_image_digest=image_digest)

        self.assertTrue(result)
        self.assertEqual(len(calls), 3)
        self.assertIn("Gateway готовий", notifications[-1])

    def test_rejects_image_backed_deploy_with_wrong_digest_before_health_check(self):
        image_ref = "ghcr.io/owner/grox-generated-projects@sha256:" + "b" * 64
        expected_digest = "sha256:" + "b" * 64
        result, calls, notifications = self.run_readiness([
            deploy_response(
                "live", include_commit=False,
                image_ref=image_ref, image_digest="sha256:" + "c" * 64,
            ),
        ], expected_commit_sha=None, expected_image_ref=image_ref,
           expected_image_digest=expected_digest)

        self.assertFalse(result)
        self.assertEqual(len(calls), 1)
        self.assertIn("точний незмінний Docker-образ", notifications[-1])

    def test_rejects_image_backed_deploy_without_image_evidence(self):
        image_ref = "ghcr.io/owner/grox-generated-projects@sha256:" + "b" * 64
        image_digest = "sha256:" + "b" * 64
        result, calls, notifications = self.run_readiness([
            deploy_response("live", include_commit=False),
        ], expected_commit_sha=None, expected_image_ref=image_ref,
           expected_image_digest=image_digest)

        self.assertFalse(result)
        self.assertEqual(len(calls), 1)
        self.assertIn("точний незмінний Docker-образ", notifications[-1])

    def test_rejects_malformed_expected_image_identity_before_network_access(self):
        namespace, aiohttp, _notifications = load_readiness_function([])
        with self.assertRaisesRegex(ValueError, "immutable image reference and digest"):
            __import__("asyncio").run(
                namespace["wait_for_generated_service_ready"](
                    "https://generated.example.onrender.com",
                    object(),
                    service_id="srv_test_123",
                    expected_image_ref="ghcr.io/owner/image:latest",
                    expected_image_digest="not-a-digest",
                )
            )
        self.assertEqual(aiohttp.session.calls, [])

    def test_rejects_ambiguous_missing_deployment_identity_mode(self):
        namespace, aiohttp, _notifications = load_readiness_function([])
        with self.assertRaisesRegex(ValueError, "exactly one expected Git commit"):
            __import__("asyncio").run(
                namespace["wait_for_generated_service_ready"](
                    "https://generated.example.onrender.com",
                    object(),
                    service_id="srv_test_123",
                )
            )
        self.assertEqual(aiohttp.session.calls, [])

    def test_rejects_malformed_expected_commit_sha_before_network_access(self):
        namespace, aiohttp, _notifications = load_readiness_function([])
        with self.assertRaisesRegex(ValueError, "valid published Git commit SHA"):
            __import__("asyncio").run(
                namespace["wait_for_generated_service_ready"](
                    "https://generated.example.onrender.com",
                    object(),
                    service_id="srv_test_123",
                    expected_commit_sha="not-a-sha",
                )
            )
        self.assertEqual(aiohttp.session.calls, [])

    def test_requires_exact_render_commit_before_health_check(self):
        expected = "a" * 40
        result, calls, notifications = self.run_readiness([
            deploy_response("live", commit_sha="b" * 40),
        ], expected_commit_sha=expected)

        self.assertFalse(result)
        self.assertEqual(len(calls), 1)
        self.assertIn("точний Git commit", notifications[-1])

    def test_rejects_deploy_change_during_health_check(self):
        result, calls, notifications = self.run_readiness([
            deploy_response("live", commit_sha="a" * 40),
            health_response({
                "status": "ok",
                "discord_ready": True,
                "bot_id": 123456789012345678,
                "guild_count": 1,
            }),
            deploy_response("live", commit_sha="a" * 40, deploy_id="dep_restarted"),
        ])

        # Same commit is insufficient: a different Render deploy ID means
        # the health response may have come from a different process generation.
        self.assertFalse(result)
        self.assertEqual(len(calls), 3)
        self.assertIn("змінився під час health check", notifications[-1].lower())

    def test_malformed_post_health_deploy_confirmation_fails_closed(self):
        result, calls, notifications = self.run_readiness([
            deploy_response("live", commit_sha="a" * 40),
            health_response({
                "status": "ok",
                "discord_ready": True,
                "bot_id": 123456789012345678,
                "guild_count": 1,
            }),
            FakeResponse(payload=json.JSONDecodeError("bad json", "{", 0)),
        ])

        self.assertFalse(result)
        self.assertEqual(len(calls), 3)
        self.assertIn("JSONDecodeError", notifications[-1])

    def test_accepts_health_only_after_expected_render_commit_is_live(self):
        expected = "a" * 40
        result, calls, notifications = self.run_readiness([
            deploy_response("live", commit_sha=expected),
            health_response({
                "status": "ok",
                "discord_ready": True,
                "bot_id": 123456789012345678,
                "guild_count": 1,
            }),
        ], expected_commit_sha=expected)

        self.assertTrue(result)
        self.assertEqual(len(calls), 3)
        self.assertIn("Gateway готовий", notifications[-1])

    def test_missing_render_commit_sha_fails_closed_when_expected(self):
        result, calls, notifications = self.run_readiness([
            deploy_response("live", include_commit=False),
        ], expected_commit_sha="a" * 40)

        self.assertFalse(result)
        self.assertEqual(len(calls), 1)
        self.assertIn("точний Git commit", notifications[-1])

    def test_rejects_ready_gateway_with_wrong_application_identity(self):
        result, calls, notifications = self.run_readiness([
            deploy_response("live"),
            health_response({
                "status": "ok",
                "discord_ready": True,
                "bot_id": 999999999999999999,
                "guild_count": 1,
            }),
        ], expected_bot_id="123456789012345678")

        self.assertFalse(result)
        self.assertEqual(len(calls), 2)
        self.assertIn("інший bot_id", notifications[-1])

    def test_accepts_ready_gateway_with_expected_application_identity(self):
        result, _calls, notifications = self.run_readiness([
            deploy_response("live"),
            health_response({
                "status": "ok",
                "discord_ready": True,
                "bot_id": 123456789012345678,
                "guild_count": 1,
            }),
        ], expected_bot_id="123456789012345678")

        self.assertTrue(result)
        self.assertIn("Gateway готовий", notifications[-1])

    def test_live_deploy_with_discord_not_ready_is_not_accepted(self):
        result, calls, notifications = self.run_readiness([
            deploy_response("live"),
            health_response({
                "status": "ok",
                "discord_ready": False,
                "bot_id": 123456789012345678,
                "guild_count": 1,
            }),
        ])

        self.assertFalse(result)
        self.assertEqual(len(calls), 2)
        self.assertIn("ще не готовий", notifications[-1])

    def test_rejects_string_bot_id_even_when_gateway_flag_is_true(self):
        result, _calls, notifications = self.run_readiness([
            deploy_response("live"),
            health_response({
                "status": "ok",
                "discord_ready": True,
                "bot_id": "123456789012345678",
                "guild_count": 1,
            }),
        ])

        self.assertFalse(result)
        self.assertIn("коректні bot_id та guild_count", notifications[-1])

    def test_does_not_mark_bot_ready_when_it_is_not_in_a_guild(self):
        result, _calls, notifications = self.run_readiness([
            deploy_response("live"),
            health_response({
                "status": "ok",
                "discord_ready": True,
                "bot_id": 123456789012345678,
                "guild_count": 0,
            }),
        ])

        self.assertFalse(result)
        self.assertTrue(any("ще не доданий" in message for message in notifications))
        self.assertTrue(any("discord.com/oauth2/authorize" in message for message in notifications))

    def test_terminal_render_deploy_failure_stops_before_health_request(self):
        result, calls, notifications = self.run_readiness([
            deploy_response("build_failed"),
        ])

        self.assertFalse(result)
        self.assertEqual(len(calls), 1)
        self.assertIn("невдалий деплой", notifications[-1])

    def test_rejects_non_json_or_non_ok_health_response(self):
        result, _calls, notifications = self.run_readiness([
            deploy_response("live"),
            FakeResponse(status=200, body="not-json"),
        ])

        self.assertFalse(result)
        self.assertIn("ще не готовий", notifications[-1])


if __name__ == "__main__":
    unittest.main()
