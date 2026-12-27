import unittest

from order_intent import has_order_intent


class OrderIntentTests(unittest.TestCase):
    def test_explicit_english_creation_request(self):
        self.assertTrue(has_order_intent("Please create a Discord bot for me."))

    def test_explicit_ukrainian_creation_request(self):
        self.assertTrue(has_order_intent("Створи мені Discord-бота."))

    def test_bot_two_prefix_is_an_explicit_request(self):
        self.assertTrue(has_order_intent("Bot 2: Discord bot that searches leads."))

    def test_bot_mention_without_request_is_not_an_order(self):
        self.assertFalse(has_order_intent("The bot sent me a notification."))

    def test_discussion_about_a_site_is_not_an_order(self):
        self.assertFalse(has_order_intent("Our website has a bot widget."))

    def test_empty_text_is_not_an_order(self):
        self.assertFalse(has_order_intent(""))


if __name__ == "__main__":
    unittest.main()
