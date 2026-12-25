import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from discord_thread_recovery import (
    DiscordThreadRateLimitRetryUnrepresentable,
    DiscordThreadRecoveryUnresolved,
    create_or_recover_order_thread,
    fetch_existing_order_thread,
)
from provider_operation_runtime import (
    ProviderOperationOutcomeUnknown,
    ProviderOperationRecoveryRequired,
    ProviderOperationRejectedNoEffect,
)


SOURCE_CHANNEL_ID = 123456789012345678
SOURCE_MESSAGE_ID = 234567890123456789
ORDER_ID = 3001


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


class MemoryLedger:
    def __init__(self, state="PLANNED", result=None):
        self.state = state
        self.result = result
        self.calls = []
        self.lock = asyncio.Lock()

    async def plan_provider_operation(self, **kwargs):
        self.calls.append(("plan", kwargs))
        return SimpleNamespace(
            operation=SimpleNamespace(state=self.state, result=self.result)
        )

    async def authorize_provider_operation(self, **kwargs):
        self.calls.append(("authorize", kwargs))
        async with self.lock:
            if self.state != "PLANNED":
                return None
            self.state = "SUBMISSION_POSSIBLE"
            return object()

    async def observe_provider_operation(self, **kwargs):
        self.calls.append(("observe", kwargs))
        async with self.lock:
            if self.state != kwargs["expected_state"]:
                raise RuntimeError("unexpected ledger state")
            self.state = kwargs["observation_state"]
            self.result = kwargs["evidence"]


class DiscordThreadOperationTests(unittest.IsolatedAsyncioTestCase):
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
        self.order = SimpleNamespace(order_id=ORDER_ID)

    async def test_fresh_order_creates_once_and_confirms_durable_identity(self):
        ledger = MemoryLedger()
        create = AsyncMock(return_value=self.thread)
        self.message.fetch_thread.side_effect = discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"), "thread not found"
        )

        result = await create_or_recover_order_thread(
            self.bot, self.message, self.order,
            order_writer=ledger, create_thread=create,
        )

        self.assertIs(result, self.thread)
        create.assert_awaited_once()
        self.assertEqual(ledger.state, "CONFIRMED")
        self.assertEqual(
            [name for name, _ in ledger.calls],
            ["plan", "authorize", "observe"],
        )
        self.assertEqual(ledger.result["thread_id"], SOURCE_MESSAGE_ID)

    async def test_existing_exact_thread_is_adopted_without_create(self):
        ledger = MemoryLedger()
        create = AsyncMock()

        result = await create_or_recover_order_thread(
            self.bot, self.message, self.order,
            order_writer=ledger, create_thread=create,
        )

        self.assertIs(result, self.thread)
        create.assert_not_awaited()
        self.assertEqual(ledger.state, "CONFIRMED")
        self.assertEqual([name for name, _ in ledger.calls], ["plan", "authorize", "observe"])

    async def test_authorized_operation_with_negative_lookup_never_resubmits(self):
        ledger = MemoryLedger(state="SUBMISSION_POSSIBLE")
        create = AsyncMock()

        self.message.fetch_thread.side_effect = discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"), "thread not found"
        )
        with self.assertRaises(ProviderOperationRecoveryRequired):
            await create_or_recover_order_thread(
                self.bot, self.message, self.order,
                order_writer=ledger, create_thread=create,
            )

        create.assert_not_awaited()
        self.assertEqual(ledger.state, "SUBMISSION_POSSIBLE")
        self.assertEqual([name for name, _ in ledger.calls], ["plan"])

    async def test_unresolved_lookup_never_authorizes_create(self):
        ledger = MemoryLedger()
        create = AsyncMock()
        self.message.fetch_thread.side_effect = discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"), "forbidden"
        )

        with self.assertRaises(ProviderOperationRecoveryRequired):
            await create_or_recover_order_thread(
                self.bot, self.message, self.order,
                order_writer=ledger, create_thread=create,
            )

        create.assert_not_awaited()
        self.assertEqual(ledger.state, "PLANNED")
        self.assertEqual([name for name, _ in ledger.calls], ["plan"])

    async def test_ambiguous_create_is_reconciled_without_second_submission(self):
        ledger = MemoryLedger()
        create = AsyncMock(side_effect=TimeoutError("response lost"))
        self.message.fetch_thread.side_effect = discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"), "thread not found"
        )

        with self.assertRaises(ProviderOperationOutcomeUnknown):
            await create_or_recover_order_thread(
                self.bot, self.message, self.order,
                order_writer=ledger, create_thread=create,
            )

        self.assertEqual(ledger.state, "OUTCOME_UNKNOWN")
        create.assert_awaited_once()

        self.message.fetch_thread.side_effect = discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"), "thread not found"
        )
        second_create = AsyncMock()
        with self.assertRaises(ProviderOperationRecoveryRequired):
            await create_or_recover_order_thread(
                self.bot, self.message, self.order,
                order_writer=ledger, create_thread=second_create,
            )

        second_create.assert_not_awaited()
        self.assertEqual(ledger.state, "OUTCOME_UNKNOWN")

    async def test_unrepresentable_retry_after_is_recorded_as_definitive_no_effect(self):
        ledger = MemoryLedger()
        self.message.fetch_thread.side_effect = discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"), "thread not found"
        )
        create = AsyncMock(
            side_effect=DiscordThreadRateLimitRetryUnrepresentable(
                "Discord 429 Retry-After could not be represented safely"
            )
        )

        with self.assertRaises(ProviderOperationRejectedNoEffect):
            await create_or_recover_order_thread(
                self.bot, self.message, self.order,
                order_writer=ledger, create_thread=create,
            )

        self.assertEqual(ledger.state, "REJECTED_NO_EFFECT")
        self.assertEqual(
            [name for name, _ in ledger.calls],
            ["plan", "authorize", "observe"],
        )
        self.assertEqual(
            ledger.calls[-1][1]["observation_state"],
            "REJECTED_NO_EFFECT",
        )
        create.assert_awaited_once()


    async def test_confirmed_ledger_requires_exact_thread_to_be_fetchable(self):
        ledger = MemoryLedger(
            state="CONFIRMED",
            result={
                "thread_id": SOURCE_MESSAGE_ID,
                "source_channel_id": SOURCE_CHANNEL_ID,
                "source_message_id": SOURCE_MESSAGE_ID,
            },
        )
        create = AsyncMock()

        result = await create_or_recover_order_thread(
            self.bot, self.message, self.order,
            order_writer=ledger, create_thread=create,
        )

        self.assertIs(result, self.thread)
        create.assert_not_awaited()
        self.assertEqual([name for name, _ in ledger.calls], ["plan"])

    async def test_late_sender_cannot_be_followed_by_duplicate_create(self):
        ledger = MemoryLedger()
        submit_entered = asyncio.Event()
        allow_submit_to_finish = asyncio.Event()
        thread_visible = asyncio.Event()
        create_a = AsyncMock()

        async def delayed_create():
            submit_entered.set()
            await allow_submit_to_finish.wait()
            thread_visible.set()
            return self.thread

        create_a.side_effect = delayed_create

        async def fetch_thread():
            if thread_visible.is_set():
                return self.thread
            raise discord.NotFound(
                SimpleNamespace(status=404, reason="Not Found"), "thread not found"
            )

        self.message.fetch_thread.side_effect = fetch_thread
        worker_a = asyncio.create_task(
            create_or_recover_order_thread(
                self.bot, self.message, self.order,
                order_writer=ledger, create_thread=create_a,
            )
        )
        await asyncio.wait_for(submit_entered.wait(), timeout=1)

        create_b = AsyncMock()
        with self.assertRaises(ProviderOperationRecoveryRequired):
            await create_or_recover_order_thread(
                self.bot, self.message, self.order,
                order_writer=ledger, create_thread=create_b,
            )

        create_b.assert_not_awaited()
        self.assertEqual(ledger.state, "SUBMISSION_POSSIBLE")

        allow_submit_to_finish.set()
        result_a = await asyncio.wait_for(worker_a, timeout=1)
        self.assertIs(result_a, self.thread)
        self.assertEqual(ledger.state, "CONFIRMED")
        create_a.assert_awaited_once()
        create_b.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
