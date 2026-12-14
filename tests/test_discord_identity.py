import unittest

from discord_identity import discord_bot_identity_matches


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


if __name__ == "__main__":
    unittest.main()
