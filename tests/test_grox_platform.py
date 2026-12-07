import unittest

from grox_platform import detect_bot_platform, is_website_project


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

    def test_telegram_is_rejected_even_for_bot_two_shortcut(self):
        self.assertEqual(
            detect_bot_platform("Bot 2: Discord bot with Telegram integration"),
            "Telegram",
        )
        self.assertEqual(
            detect_bot_platform(
                "Bot 2: Discord bot with Telegram integration",
                bot2=True,
            ),
            "Telegram",
        )

    def test_negated_telegram_does_not_override_bot_two(self):
        self.assertEqual(
            detect_bot_platform("Bot 2: Discord bot without Telegram", bot2=True),
            "Discord",
        )

    def test_bot_two_is_discord_only_even_with_telegram_mention(self):
        self.assertEqual(
            detect_bot_platform("Bot 2: Discord bot, do not add Telegram."),
            "Discord",
        )


    def test_detects_website_requests(self):
        self.assertTrue(is_website_project("Зроби мені сайт"))
        self.assertTrue(is_website_project("Create a landing page"))

    def test_ignores_negated_website_mentions(self):
        self.assertFalse(is_website_project("Не роби сайт, потрібен Discord бот"))
        self.assertFalse(is_website_project("Do not create a website"))

    def test_does_not_misclassify_bot_health_endpoint_as_website(self):
        self.assertFalse(is_website_project("Create a Discord bot with an HTTP health endpoint"))


    def test_whatsapp_is_rejected_even_when_discord_is_also_requested(self):
        self.assertEqual(
            detect_bot_platform("Create a Discord bot with WhatsApp integration"),
            "WhatsApp",
        )

    def test_whatsapp_is_rejected_even_for_bot_two_shortcut(self):
        self.assertEqual(
            detect_bot_platform("Bot 2: Discord bot with WhatsApp integration"),
            "WhatsApp",
        )
        self.assertEqual(
            detect_bot_platform(
                "Bot 2: Discord bot with WhatsApp integration",
                bot2=True,
            ),
            "WhatsApp",
        )

    def test_negated_whatsapp_does_not_override_bot_two(self):
        self.assertEqual(
            detect_bot_platform("Bot 2: Discord bot without WhatsApp", bot2=True),
            "Discord",
        )

    def test_negated_whatsapp_does_not_override_discord(self):
        self.assertEqual(
            detect_bot_platform("Create a Discord bot without WhatsApp"),
            "Discord",
        )

    def test_generic_bot_without_platform(self):
        self.assertEqual(detect_bot_platform("Створи програмного бота."), "Software bot")


if __name__ == "__main__":
    unittest.main()
