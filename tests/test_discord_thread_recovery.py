import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from discord_thread_recovery import fetch_existing_order_thread


SOURCE_CHANNEL_ID = 123456789012345678
SOURCE_MESSAGE_ID = 234567890123456789


class ExistingOrderThreadRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = MagicMock()
        self.channel = MagicMock()
        self.channel.id = SOURCE_CHANNEL_ID
        self.channel.fetch_message = AsyncMock()
        self.bot.get_channel.return_value = self.channel

        self.thread = MagicMock(spec=discord.Thread)
        self.thread.id = SOURCE_MESSAGE_ID
        self.thread.parent_id = SOURCE_CHANNEL_ID

        self.message = SimpleNamespace(
            id=SOURCE_MESSAGE_ID,
            channel=SimpleNamespace(id=SOURCE_CHANNEL_ID),
            fetch_thread=AsyncMock(return_value=self.thread),
        )
        self.channel.fetch_message.return_value = self.message

    async def test_finds_only_thread_attached_to_exact_source_message(self):
        result = await fetch_existing_order_thread(
            self.bot,
            source_channel_id=SOURCE_CHANNEL_ID,
            source_message_id=SOURCE_MESSAGE_ID,
        )

        self.assertEqual(result.status, "found")
        self.assertIs(result.thread, self.thread)
        self.channel.fetch_message.assert_awaited_once_with(SOURCE_MESSAGE_ID)
        self.message.fetch_thread.assert_awaited_once_with()


    async def test_wrong_parent_channel_object_is_rejected_before_message_fetch(self):
        self.channel.id = SOURCE_CHANNEL_ID + 1

        result = await fetch_existing_order_thread(
            self.bot,
            source_channel_id=SOURCE_CHANNEL_ID,
            source_message_id=SOURCE_MESSAGE_ID,
        )

        self.assertEqual(result.status, "unresolved")
        self.assertEqual(result.reason, "source_channel_identity_mismatch")
        self.channel.fetch_message.assert_not_awaited()

    async def test_fetches_uncached_parent_channel_by_exact_id(self):
        self.bot.get_channel.return_value = None
        self.bot.fetch_channel = AsyncMock(return_value=self.channel)

        result = await fetch_existing_order_thread(
            self.bot,
            source_channel_id=SOURCE_CHANNEL_ID,
            source_message_id=SOURCE_MESSAGE_ID,
        )

        self.assertEqual(result.status, "found")
        self.bot.fetch_channel.assert_awaited_once_with(SOURCE_CHANNEL_ID)


    async def test_inaccessible_parent_channel_is_unresolved(self):
        self.bot.get_channel.return_value = None
        self.bot.fetch_channel = AsyncMock(side_effect=discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"),
            "forbidden",
        ))

        result = await fetch_existing_order_thread(
            self.bot,
            source_channel_id=SOURCE_CHANNEL_ID,
            source_message_id=SOURCE_MESSAGE_ID,
        )

        self.assertEqual(result.status, "unresolved")
        self.assertEqual(result.reason, "source_channel_unavailable")
        self.channel.fetch_message.assert_not_awaited()

    async def test_non_messageable_parent_channel_is_unresolved(self):
        self.bot.get_channel.return_value = SimpleNamespace(id=SOURCE_CHANNEL_ID)

        result = await fetch_existing_order_thread(
            self.bot,
            source_channel_id=SOURCE_CHANNEL_ID,
            source_message_id=SOURCE_MESSAGE_ID,
        )

        self.assertEqual(result.status, "unresolved")
        self.assertEqual(result.reason, "source_channel_not_messageable")

    async def test_unexpected_thread_response_type_is_unresolved(self):
        self.message.fetch_thread.return_value = SimpleNamespace(
            id=SOURCE_MESSAGE_ID,
            parent_id=SOURCE_CHANNEL_ID,
        )

        result = await fetch_existing_order_thread(
            self.bot,
            source_channel_id=SOURCE_CHANNEL_ID,
            source_message_id=SOURCE_MESSAGE_ID,
        )

        self.assertEqual(result.status, "unresolved")
        self.assertEqual(result.reason, "response_not_thread")

    async def test_thread_not_found_is_the_only_absent_result(self):
        self.message.fetch_thread.side_effect = discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"),
            "thread not found",
        )

        result = await fetch_existing_order_thread(
            self.bot,
            source_channel_id=SOURCE_CHANNEL_ID,
            source_message_id=SOURCE_MESSAGE_ID,
        )

        self.assertEqual(result.status, "absent")
        self.assertIsNone(result.thread)

    async def test_missing_source_message_is_unresolved_not_absent(self):
        self.channel.fetch_message.side_effect = discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"),
            "source message not found",
        )

        result = await fetch_existing_order_thread(
            self.bot,
            source_channel_id=SOURCE_CHANNEL_ID,
            source_message_id=SOURCE_MESSAGE_ID,
        )

        self.assertEqual(result.status, "unresolved")
        self.assertEqual(result.reason, "source_message_unavailable")

    async def test_forbidden_thread_lookup_is_unresolved(self):
        self.message.fetch_thread.side_effect = discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"),
            "forbidden",
        )

        result = await fetch_existing_order_thread(
            self.bot,
            source_channel_id=SOURCE_CHANNEL_ID,
            source_message_id=SOURCE_MESSAGE_ID,
        )

        self.assertEqual(result.status, "unresolved")
        self.assertEqual(result.reason, "thread_lookup_failed")

    async def test_http_failure_does_not_authorize_thread_creation(self):
        self.message.fetch_thread.side_effect = discord.HTTPException(
            SimpleNamespace(status=500, reason="Server Error"),
            "temporary failure",
        )

        result = await fetch_existing_order_thread(
            self.bot,
            source_channel_id=SOURCE_CHANNEL_ID,
            source_message_id=SOURCE_MESSAGE_ID,
        )

        self.assertEqual(result.status, "unresolved")
        self.assertEqual(result.reason, "thread_lookup_failed")

    async def test_wrong_thread_starter_is_rejected(self):
        self.thread.id = SOURCE_MESSAGE_ID + 1

        result = await fetch_existing_order_thread(
            self.bot,
            source_channel_id=SOURCE_CHANNEL_ID,
            source_message_id=SOURCE_MESSAGE_ID,
        )

        self.assertEqual(result.status, "unresolved")
        self.assertEqual(result.reason, "thread_starter_mismatch")

    async def test_wrong_parent_channel_is_rejected(self):
        self.thread.parent_id = SOURCE_CHANNEL_ID + 1

        result = await fetch_existing_order_thread(
            self.bot,
            source_channel_id=SOURCE_CHANNEL_ID,
            source_message_id=SOURCE_MESSAGE_ID,
        )

        self.assertEqual(result.status, "unresolved")
        self.assertEqual(result.reason, "thread_parent_mismatch")

    async def test_mismatched_source_message_identity_is_rejected(self):
        self.message.id = SOURCE_MESSAGE_ID + 1

        result = await fetch_existing_order_thread(
            self.bot,
            source_channel_id=SOURCE_CHANNEL_ID,
            source_message_id=SOURCE_MESSAGE_ID,
        )

        self.assertEqual(result.status, "unresolved")
        self.assertEqual(result.reason, "source_message_identity_mismatch")
        self.message.fetch_thread.assert_not_awaited()

    async def test_invalid_or_boolean_snowflakes_fail_closed(self):
        for channel_id, message_id in (
            (0, SOURCE_MESSAGE_ID),
            (-1, SOURCE_MESSAGE_ID),
            (True, SOURCE_MESSAGE_ID),
            (SOURCE_CHANNEL_ID, 0),
            (SOURCE_CHANNEL_ID, False),
        ):
            with self.subTest(channel_id=channel_id, message_id=message_id):
                result = await fetch_existing_order_thread(
                    self.bot,
                    source_channel_id=channel_id,
                    source_message_id=message_id,
                )
                self.assertEqual(result.status, "unresolved")

        self.bot.get_channel.assert_not_called()


if __name__ == "__main__":
    unittest.main()
