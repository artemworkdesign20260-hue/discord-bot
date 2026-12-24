import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from discord_thread_recovery import (
    DiscordThreadRecoveryUnresolved,
    create_or_recover_order_thread,
    fetch_existing_order_thread,
)
from provider_operation_runtime import ProviderOperationRecoveryRequired


SOURCE_CHANNEL_ID = 123456789012345678
SOURCE_MESSAGE_ID = 234567890123456789
ORDER_ID = 41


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

        with self.assertRaises(DiscordThreadRecoveryUnresolved):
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

        with self.assertRaises(Exception):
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
