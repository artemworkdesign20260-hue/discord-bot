import unittest

import ast
import re
from pathlib import Path

from grox_platform import detect_bot_platform, is_website_project



def load_is_bot2_project():
    source = Path(__file__).resolve().parents[1].joinpath("main.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    function = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "is_bot2_project"
    )
    isolated = ast.Module(body=[function], type_ignores=[])
    namespace = {"re": re, "detect_bot_platform": detect_bot_platform}
    exec(compile(isolated, "main.py", "exec"), namespace)
    return namespace["is_bot2_project"]


class PlatformDetectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.is_bot2_project = staticmethod(load_is_bot2_project())


    def test_bot_two_shortcut_rejects_whatsapp_request(self):
        self.assertFalse(
            self.is_bot2_project("Bot 2: Discord bot with WhatsApp integration")
        )

    def test_bot_two_shortcut_rejects_telegram_request(self):
        self.assertFalse(
            self.is_bot2_project("Bot 2: Discord bot with Telegram integration")
        )

    def test_bot_two_shortcut_accepts_discord_only_request(self):
        self.assertTrue(
            self.is_bot2_project("Bot 2: Discord bot without Telegram or WhatsApp")
        )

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

    def test_platform_mentions_negated_after_the_name(self):
        self.assertEqual(
            detect_bot_platform("Створи Discord-бота, Telegram не додавай."),
            "Discord",
        )
        self.assertEqual(
            detect_bot_platform("Create a Discord bot; do not add Telegram."),
            "Discord",
        )

    def test_platform_mentions_with_english_not_needed_are_negated(self):
        self.assertEqual(
            detect_bot_platform("Create a Discord bot; Telegram is not needed."),
            "Discord",
        )
        self.assertEqual(
            detect_bot_platform("Create a Discord bot; Telegram isn't required."),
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

    def test_bot2_website_lead_search_is_not_a_website_build(self):
        self.assertFalse(
            is_website_project(
                "Bot 2: Discord bot that finds leads from people looking for a website"
            )
        )
        self.assertFalse(
            is_website_project(
                "Bot 2: Discord bot that scans messages where people need websites"
            )
        )

    def test_bot2_explicit_website_creation_is_still_rejected(self):
        self.assertTrue(
            is_website_project("Bot 2: create a website dashboard for lead management")
        )
        self.assertTrue(
            is_website_project("Bot 2: Discord bot with a website dashboard")
        )

    def test_ignores_negated_website_mentions(self):
        self.assertFalse(is_website_project("Не роби сайт, потрібен Discord бот"))
        self.assertFalse(is_website_project("Do not create a website"))

    def test_detects_web_application_requests(self):
        self.assertTrue(is_website_project("Build a web app"))
        self.assertTrue(is_website_project("Create a вебзастосунок"))

    def test_detects_website_even_when_discord_bot_is_also_requested(self):
        self.assertTrue(
            is_website_project("Create a Discord bot and a website dashboard")
        )

    def test_does_not_misclassify_bot_health_endpoint_as_website(self):
        self.assertFalse(is_website_project("Create a Discord bot with an HTTP health endpoint"))


    def test_bot_that_integrates_with_existing_website_is_not_a_website_project(self):
        self.assertFalse(
            is_website_project(
                "Create a Discord bot that checks my existing website's uptime."
            )
        )
        self.assertFalse(
            is_website_project(
                "Build a bot that posts updates from my website."
            )
        )
        self.assertFalse(
            is_website_project(
                "Створи Discord-бота, який перевіряє доступність мого сайту."
            )
        )
        self.assertFalse(
            is_website_project(
                "Зроби бота, який надсилає оновлення з мого сайту."
            )
        )

    def test_bot_with_explicit_website_dashboard_remains_unsupported(self):
        self.assertTrue(
            is_website_project("Create a Discord bot with a website dashboard.")
        )

    def test_building_a_website_alongside_a_bot_remains_unsupported(self):
        self.assertTrue(
            is_website_project("Create a Discord bot and a website dashboard.")
        )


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
