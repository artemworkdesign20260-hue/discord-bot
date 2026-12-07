import unittest

from grox_platform import detect_bot_platform


class PlatformDetectionTests(unittest.TestCase):
    def test_discord_request_with_telegram_exclusion(self):
        self.assertEqual(
            detect_bot_platform("Створи Discord-бота, не Telegram."),
            "Discord",
        )

    def test_discord_request_with_without_telegram(self):
        self.assertEqual(
            detect_bot_platform("Build a Discord bot without Telegram support."),
            "Discord",
        )

    def test_telegram_only_request_is_not_misclassified(self):
        self.assertEqual(
            detect_bot_platform("Створи Telegram-бота."),
            "Telegram",
        )

    def test_positive_multi_platform_request_is_rejected_as_telegram(self):
        self.assertEqual(
            detect_bot_platform("Create a Discord and Telegram bot."),
            "Telegram",
        )

    def test_negated_discord_does_not_override_telegram_request(self):
        self.assertEqual(
            detect_bot_platform("Not Discord; make a Telegram bot."),
            "Telegram",
        )

    def test_bot_two_is_discord_only_even_with_telegram_mention(self):
        self.assertEqual(
            detect_bot_platform("Bot 2: Discord bot, do not add Telegram."),
            "Discord",
        )

    def test_generic_bot_without_platform(self):
        self.assertEqual(detect_bot_platform("Створи програмного бота."), "Software bot")


if __name__ == "__main__":
    unittest.main()
