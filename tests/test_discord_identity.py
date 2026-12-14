import unittest
from unittest.mock import patch

from discord_identity import (
    discord_bot_identity_matches,
    fetch_generated_discord_bot_identity,
    _RejectDiscordRedirects,
)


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
    async def test_redirects_are_not_followed_for_authorization_header(self):
        handler = _RejectDiscordRedirects()
        self.assertIsNone(
            handler.redirect_request(
                None, None, 302, "Found", {}, "https://attacker.example/collect"
            )
        )

    async def test_fetches_bot_identity_from_discord_and_trims_token(self):
        with patch(
            "discord_identity._request_discord_identity",
            return_value=(200, b'{"id":"123456789012345678","bot":true}'),
        ) as request:
            result = await fetch_generated_discord_bot_identity("  secret-token  ")

        self.assertEqual(result, 123456789012345678)
        request.assert_called_once_with("secret-token")

    async def test_rejects_missing_token_without_making_request(self):
        with patch("discord_identity._request_discord_identity") as request:
            with self.assertRaisesRegex(RuntimeError, "token is missing"):
                await fetch_generated_discord_bot_identity("  ")
        request.assert_not_called()

    async def test_rejects_discord_api_error_without_exposing_token(self):
        with patch(
            "discord_identity._request_discord_identity",
            return_value=(401, b""),
        ) as request:
            with self.assertRaisesRegex(RuntimeError, "HTTP 401") as raised:
                await fetch_generated_discord_bot_identity("private-token")
        self.assertNotIn("private-token", str(raised.exception))
        request.assert_called_once_with("private-token")

    async def test_rejects_user_identity_instead_of_bot_identity(self):
        with patch(
            "discord_identity._request_discord_identity",
            return_value=(200, b'{"id":"123456789012345678","bot":false}'),
        ):
            with self.assertRaisesRegex(RuntimeError, "valid bot identity"):
                await fetch_generated_discord_bot_identity("private-token")

    async def test_rejects_non_ascii_or_non_numeric_discord_ids(self):
        for bot_id in ("１２３４５６", "abc123", ""):
            body = ('{"id":"' + bot_id + '","bot":true}').encode()
            with self.subTest(bot_id=bot_id):
                with patch(
                    "discord_identity._request_discord_identity",
                    return_value=(200, body),
                ):
                    with self.assertRaisesRegex(RuntimeError, "valid bot identity"):
                        await fetch_generated_discord_bot_identity("private-token")

    async def test_rejects_invalid_json_from_discord(self):
        with patch(
            "discord_identity._request_discord_identity",
            return_value=(200, b"not-json"),
        ):
            with self.assertRaisesRegex(RuntimeError, "valid JSON"):
                await fetch_generated_discord_bot_identity("private-token")


    async def test_network_failure_does_not_expose_token(self):
        from urllib.error import URLError

        with patch("discord_identity.build_opener") as build_opener:
            build_opener.return_value.open.side_effect = URLError("private-token")
            with self.assertRaisesRegex(RuntimeError, "Could not independently verify") as raised:
                await fetch_generated_discord_bot_identity("private-token")
        self.assertNotIn("private-token", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
