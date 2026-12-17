import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
import unittest


class FakeResponse:
    def __init__(self, status=200, payload=None, json_error=None):
        self.status = status
        self.payload = payload
        self.json_error = json_error

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self, content_type=None):
        if self.json_error:
            raise self.json_error
        return self.payload


class FakeSession:
    def __init__(self, response=None, request_error=None):
        self.response = response
        self.request_error = request_error
        self.request_url = None
        self.request_headers = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def get(self, url, headers):
        self.request_url = url
        self.request_headers = headers
        if self.request_error:
            class FailedRequest:
                async def __aenter__(inner_self):
                    raise self.request_error

                async def __aexit__(inner_self, exc_type, exc, tb):
                    return False

            return FailedRequest()
        return self.response


class FakeClientError(Exception):
    pass


def load_validator(session):
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "validate_discord_bot_token"
    )
    module = ast.Module(body=[function], type_ignores=[])
    namespace = {
        "aiohttp": SimpleNamespace(
            ClientTimeout=lambda total: total,
            ClientSession=lambda timeout: session,
            ClientError=FakeClientError,
        ),
        "asyncio": asyncio,
    }
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["validate_discord_bot_token"]


class ValidateDiscordBotTokenTests(unittest.IsolatedAsyncioTestCase):
    async def test_returns_id_for_confirmed_bot_and_uses_bot_authorization(self):
        session = FakeSession(
            response=FakeResponse(
                payload={"id": "123456789012345678", "bot": True}
            )
        )
        validator = load_validator(session)

        result = await validator("secret-token-value")

        self.assertEqual(result, "123456789012345678")
        self.assertEqual(
            session.request_url,
            "https://discord.com/api/v10/users/@me",
        )
        self.assertEqual(
            session.request_headers,
            {"Authorization": "Bot secret-token-value"},
        )

    async def test_rejects_non_success_http_status(self):
        session = FakeSession(response=FakeResponse(status=401))
        self.assertIsNone(await load_validator(session)("invalid-token"))

    async def test_rejects_user_account_and_malformed_payloads(self):
        payloads = (
            {"id": "123456789012345678", "bot": False},
            {"id": "not-an-id", "bot": True},
            {"id": "1234567890123456", "bot": True},
            {"id": "123456789012345678901", "bot": True},
            ["123456789012345678", True],
            None,
        )
        for payload in payloads:
            with self.subTest(payload=payload):
                session = FakeSession(response=FakeResponse(payload=payload))
                self.assertIsNone(
                    await load_validator(session)("invalid-token")
                )

    async def test_rejects_invalid_json(self):
        session = FakeSession(
            response=FakeResponse(json_error=ValueError("invalid JSON"))
        )
        self.assertIsNone(await load_validator(session)("invalid-token"))

    async def test_fails_closed_on_discord_network_error(self):
        session = FakeSession(request_error=FakeClientError("network failure"))
        self.assertIsNone(await load_validator(session)("token"))

    async def test_fails_closed_on_timeout(self):
        session = FakeSession(request_error=asyncio.TimeoutError())
        self.assertIsNone(await load_validator(session)("token"))


if __name__ == "__main__":
    unittest.main()
