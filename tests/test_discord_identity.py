import unittest
from unittest.mock import patch

from discord_identity import (
    discord_bot_identity_matches,
    fetch_generated_discord_bot_identity,
)


class FakeDiscordResponse:
    def __init__(self, status, payload):
        self.status = status
        self.payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def json(self, content_type=None):
        return self.payload


class FakeDiscordSession:
    def __init__(self, response):
        self.response = response
        self.request_url = None
        self.request_headers = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    def get(self, url, headers):
        self.request_url = url
        self.request_headers = headers
        return self.response


class DiscordBotIdentityTests(unittest.TestCase):
    def test_accepts_matching_positive_discord_snowflake_ids(self):
        self.assertTrue(discord_bot_identity_matches(123456789012345678, 123456789012345678))

    def test_rejects_different_bot_id(self):
        self.assertFalse(discord_bot_identity_matches(123456789012345678, 987654321098765432))

    def test_rejects_missing_or_non_integer_ids(self):
        for expected, reported in (
            (None, 123),
            (123, None),
            ("123", 123),
            (123, "123"),
            (True, 1),
            (1, True),
            (0, 0),
            (-1, -1),
        ):
            with self.subTest(expected=expected, reported=reported):
                self.assertFalse(discord_bot_identity_matches(expected, reported))


class DiscordIdentityApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetches_bot_identity_from_discord_and_trims_token(self):
        response = FakeDiscordResponse(
            200, {"id": "123456789012345678", "bot": True}
        )
        session = FakeDiscordSession(response)
        with patch("discord_identity.aiohttp.ClientSession", return_value=session):
            result = await fetch_generated_discord_bot_identity("  secret-token  ")

        self.assertEqual(result, 123456789012345678)
        self.assertEqual(
            session.request_url, "https://discord.com/api/v10/users/@me"
        )
        self.assertEqual(
            session.request_headers, {"Authorization": "Bot secret-token"}
        )

    async def test_rejects_missing_token_without_making_request(self):
        with self.assertRaisesRegex(RuntimeError, "token is missing"):
            await fetch_generated_discord_bot_identity("  ")

    async def test_rejects_discord_api_error_without_exposing_token(self):
        session = FakeDiscordSession(FakeDiscordResponse(401, {"message": "Unauthorized"}))
        with patch("discord_identity.aiohttp.ClientSession", return_value=session):
            with self.assertRaisesRegex(RuntimeError, "HTTP 401") as raised:
                await fetch_generated_discord_bot_identity("private-token")
        self.assertNotIn("private-token", str(raised.exception))

    async def test_rejects_user_identity_instead_of_bot_identity(self):
        session = FakeDiscordSession(
            FakeDiscordResponse(200, {"id": "123456789012345678", "bot": False})
        )
        with patch("discord_identity.aiohttp.ClientSession", return_value=session):
            with self.assertRaisesRegex(RuntimeError, "valid bot identity"):
                await fetch_generated_discord_bot_identity("private-token")

    async def test_rejects_non_ascii_or_non_numeric_discord_ids(self):
        for bot_id in ("１２３４５６", "abc123", ""):
            session = FakeDiscordSession(
                FakeDiscordResponse(200, {"id": bot_id, "bot": True})
            )
            with self.subTest(bot_id=bot_id):
                with patch("discord_identity.aiohttp.ClientSession", return_value=session):
                    with self.assertRaisesRegex(RuntimeError, "valid bot identity"):
                        await fetch_generated_discord_bot_identity("private-token")


if __name__ == "__main__":
    unittest.main()
