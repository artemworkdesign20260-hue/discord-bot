import json
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

import render_tenant_http as http


class FakeContent:
    def __init__(self, raw):
        self.raw = raw

    async def read(self, size):
        return self.raw[:size]


class FakeResponse:
    def __init__(self, status=200, payload=None):
        self.status = status
        self.content = FakeContent(
            b"" if payload is None else json.dumps(payload).encode("utf-8")
        )
        self.request_kwargs = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeSession:
    def __init__(self, response):
        self.response = response
        self.kwargs = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def request(self, *args, **kwargs):
        self.kwargs = (args, kwargs)
        return self.response

    def get(self, *args, **kwargs):
        self.kwargs = (args, kwargs)
        return self.response


class RenderTenantHttpTests(unittest.IsolatedAsyncioTestCase):
    def test_render_api_url_is_host_pinned(self):
        self.assertTrue(http._allowed_render_api_url(
            "https://api.render.com/v1/services/srv-12345678/deploys"
        ))
        for url in (
            "http://api.render.com/v1/services/srv-12345678/deploys",
            "https://evil.example/v1/services/srv-12345678/deploys",
            "https://api.render.com.evil.example/v1/services/srv-12345678/deploys",
            "https://user:pass@api.render.com/v1/services/srv-12345678/deploys",
            "https://api.render.com:444/v1/services/srv-12345678/deploys",
            "https://api.render.com/v1/other",
        ):
            with self.subTest(url=url):
                self.assertFalse(http._allowed_render_api_url(url))

    def test_health_url_is_exact_https_onrender_health_endpoint(self):
        self.assertTrue(http._allowed_tenant_health_url(
            "https://grox-tenant.onrender.com/health"
        ))
        for url in (
            "http://grox-tenant.onrender.com/health",
            "https://onrender.com/health",
            "https://grox-tenant.onrender.com.evil.example/health",
            "https://user@grox-tenant.onrender.com/health",
            "https://grox-tenant.onrender.com:444/health",
            "https://grox-tenant.onrender.com/health?x=1",
            "https://grox-tenant.onrender.com/",
        ):
            with self.subTest(url=url):
                self.assertFalse(http._allowed_tenant_health_url(url))

    def test_health_payload_requires_exact_bot_and_joined_guild(self):
        self.assertTrue(http._ready_health_payload({
            "status": "ok", "discord_ready": True,
            "bot_id": 12345678901234567, "guild_count": 1,
        }, "12345678901234567"))
        self.assertFalse(http._ready_health_payload({
            "status": "ok", "discord_ready": True,
            "bot_id": 12345678901234568, "guild_count": 1,
        }, "12345678901234567"))
        self.assertFalse(http._ready_health_payload({
            "status": "ok", "discord_ready": True,
            "bot_id": 12345678901234567, "guild_count": 0,
        }, "12345678901234567"))
        self.assertFalse(http._ready_health_payload({
            "status": "ok", "discord_ready": False,
            "bot_id": 12345678901234567, "guild_count": 1,
        }, "12345678901234567"))
        self.assertFalse(http._ready_health_payload(
            ["ok", True], "12345678901234567"
        ))

    async def test_api_adapter_disables_redirects_and_parses_json(self):
        response = FakeResponse(202, {"deploy": {"id": "dep-12345678"}})
        session = FakeSession(response)
        factory = Mock(return_value=session)
        fake_aiohttp = SimpleNamespace(ClientSession=factory, ClientTimeout=lambda **kwargs: kwargs)
        with patch.object(http, "aiohttp", fake_aiohttp):
            status, body = await http.aiohttp_render_request_json(
                "POST",
                "https://api.render.com/v1/services/srv-12345678/deploys",
                headers={"Authorization": "Bearer test-key"},
                payload={"commitId": "a" * 40},
            )
        self.assertEqual(status, 202)
        self.assertEqual(body["deploy"]["id"], "dep-12345678")
        self.assertFalse(session.kwargs[1]["allow_redirects"])

    async def test_api_adapter_rejects_non_render_target_before_network(self):
        factory = Mock()
        fake_aiohttp = SimpleNamespace(ClientSession=factory, ClientTimeout=lambda **kwargs: kwargs)
        with patch.object(http, "aiohttp", fake_aiohttp):
            with self.assertRaises(ValueError):
                await http.aiohttp_render_request_json(
                    "POST", "https://evil.example/v1/services/srv-12345678/deploys",
                    headers={"Authorization": "Bearer test-key"},
                )
        factory.assert_not_called()

    async def test_api_adapter_rejects_missing_authorization(self):
        factory = Mock()
        fake_aiohttp = SimpleNamespace(ClientSession=factory, ClientTimeout=lambda **kwargs: kwargs)
        with patch.object(http, "aiohttp", fake_aiohttp):
            with self.assertRaises(ValueError):
                await http.aiohttp_render_request_json(
                    "GET", "https://api.render.com/v1/services/srv-12345678",
                    headers={},
                )
        factory.assert_not_called()

    async def test_health_adapter_requires_valid_ready_payload(self):
        response = FakeResponse(200, {
            "status": "ok", "discord_ready": True,
            "bot_id": 12345678901234567, "guild_count": 1,
        })
        session = FakeSession(response)
        factory = Mock(return_value=session)
        fake_aiohttp = SimpleNamespace(ClientSession=factory, ClientTimeout=lambda **kwargs: kwargs)
        with patch.object(http, "aiohttp", fake_aiohttp):
            result = await http.aiohttp_tenant_health_check(
                "https://grox-tenant.onrender.com/health",
                expected_bot_id="12345678901234567",
            )
        self.assertTrue(result)
        self.assertFalse(session.kwargs[1]["allow_redirects"])

    async def test_health_adapter_rejects_invalid_target_without_network(self):
        factory = Mock()
        fake_aiohttp = SimpleNamespace(ClientSession=factory, ClientTimeout=lambda **kwargs: kwargs)
        with patch.object(http, "aiohttp", fake_aiohttp):
            result = await http.aiohttp_tenant_health_check(
                "https://attacker.example/health",
                expected_bot_id="12345678901234567",
            )
        self.assertFalse(result)
        factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
