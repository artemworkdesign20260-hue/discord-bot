import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from discord_completion_runtime import (
    completion_notice_nonce,
    send_discord_message_once,
    send_order_completion_notice,
)
from order_lease_persistence import OrderLeaseOwnershipLost, OrderLeasePersistenceUncertain
from provider_operation_runtime import (
    ProviderOperationOutcomeUnknown,
    ProviderOperationRecoveryRequired,
    ProviderOperationRejectedNoEffect,
)


class FakeWriter:
    def __init__(self, state="PLANNED", result=None):
        self.state = state
        self.result = result
        self.calls = []

    async def plan_provider_operation(self, **kwargs):
        self.calls.append(("plan", kwargs))
        return SimpleNamespace(
            operation=SimpleNamespace(state=self.state, result=self.result)
        )

    async def authorize_provider_operation(self, **kwargs):
        self.calls.append(("authorize", kwargs))
        if self.state != "PLANNED":
            return None
        self.state = "SUBMISSION_POSSIBLE"
        return object()

    async def observe_provider_operation(self, **kwargs):
        self.calls.append(("observe", kwargs))
        self.state = kwargs["observation_state"]
        self.result = kwargs["evidence"]


class FakeChannel:
    def __init__(self, channel_id=123, messages=(), history_error=None):
        self.id = channel_id
        self.messages = list(messages)
        self.history_error = history_error
        self.history_calls = []

    async def history(self, *, limit):
        self.history_calls.append(limit)
        if self.history_error:
            raise self.history_error
        for message in self.messages:
            yield message


class FakeRoute:
    def __init__(self, method, path, **parameters):
        self.method = method
        self.path = path
        self.parameters = parameters


class FakeHttpClient:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def request(self, route, **kwargs):
        self.calls.append((route, kwargs))
        return self.response


class DiscordCompletionRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_discord_rest_sender_uses_enforce_nonce_and_no_mentions(self):
        channel = FakeChannel(channel_id=123)
        http = FakeHttpClient({"id": "987654321", "channel_id": "123"})

        result = await send_discord_message_once(
            http,
            FakeRoute,
            channel,
            "🟢 Order #41 completed",
            "a" * 25,
        )

        self.assertEqual(result, {"message_id": "987654321", "channel_id": "123"})
        route, kwargs = http.calls[0]
        self.assertEqual(route.method, "POST")
        self.assertEqual(route.path, "/channels/{channel_id}/messages")
        self.assertEqual(route.parameters, {"channel_id": 123})
        self.assertEqual(kwargs["json"]["nonce"], "a" * 25)
        self.assertTrue(kwargs["json"]["enforce_nonce"])
        self.assertEqual(kwargs["json"]["allowed_mentions"], {"parse": []})

    async def test_discord_rest_sender_rejects_mismatched_channel_response(self):
        channel = FakeChannel(channel_id=123)
        http = FakeHttpClient({"id": "987654321", "channel_id": "999"})
        with self.assertRaisesRegex(ValueError, "different channel"):
            await send_discord_message_once(
                http,
                FakeRoute,
                channel,
                "🟢 Order #41 completed",
                "a" * 25,
            )

    async def test_fresh_notice_is_sent_once_and_confirmed(self):
        writer = FakeWriter()
        channel = FakeChannel()
        send_once = AsyncMock(return_value={
            "message_id": "987654321",
            "channel_id": "123",
        })
        content = "🟢 Order #41 completed"

        result = await send_order_completion_notice(
            writer,
            order_id=41,
            channel=channel,
            bot_user_id=777,
            content=content,
            send_once=send_once,
            definitive_no_effect=lambda _error: False,
        )

        self.assertEqual(result["message_id"], "987654321")
        self.assertFalse(result["reconciled"])
        send_once.assert_awaited_once_with(
            content, completion_notice_nonce(order_id=41, channel_id=123)
        )
        self.assertEqual([call[0] for call in writer.calls], ["plan", "authorize", "observe"])
        self.assertEqual(writer.calls[-1][1]["observation_state"], "CONFIRMED")
        identity = writer.calls[0][1]["provider_identity"]
        self.assertEqual(identity["bot_user_id"], "777")
        self.assertNotIn(content, repr(identity))

    async def test_planned_notice_adopts_legacy_message_from_full_history(self):
        writer = FakeWriter(state="PLANNED")
        content = "🟢 Order #41 completed"
        channel = FakeChannel(messages=[
            SimpleNamespace(
                id=987654321,
                author=SimpleNamespace(id=777),
                content=content,
            )
        ])
        send_once = AsyncMock()

        result = await send_order_completion_notice(
            writer,
            order_id=41,
            channel=channel,
            bot_user_id=777,
            content=content,
            send_once=send_once,
            definitive_no_effect=lambda _error: False,
            history_limit=None,
            reconcile_planned=True,
        )

        self.assertEqual(result["message_id"], "987654321")
        self.assertTrue(result["reconciled"])
        self.assertEqual(channel.history_calls, [None])
        send_once.assert_not_awaited()
        self.assertEqual([call[0] for call in writer.calls], ["plan", "authorize", "observe"])
        self.assertEqual(writer.calls[-1][1]["expected_state"], "SUBMISSION_POSSIBLE")

    async def test_planned_notice_history_error_blocks_first_submission(self):
        writer = FakeWriter(state="PLANNED")
        channel = FakeChannel(history_error=TimeoutError("history unavailable"))
        send_once = AsyncMock()

        with self.assertRaises(ProviderOperationRecoveryRequired):
            await send_order_completion_notice(
                writer,
                order_id=41,
                channel=channel,
                bot_user_id=777,
                content="🟢 Order #41 completed",
                send_once=send_once,
                definitive_no_effect=lambda _error: False,
                history_limit=None,
                reconcile_planned=True,
            )

        send_once.assert_not_awaited()
        self.assertEqual(writer.state, "PLANNED")
        self.assertEqual([call[0] for call in writer.calls], ["plan"])

    async def test_confirmed_notice_reuses_saved_evidence_without_sending(self):
        evidence = {"message_id": "987654321", "channel_id": "123"}
        writer = FakeWriter(state="CONFIRMED", result=evidence)
        channel = FakeChannel()
        send_once = AsyncMock()

        result = await send_order_completion_notice(
            writer,
            order_id=41,
            channel=channel,
            bot_user_id=777,
            content="🟢 Order #41 completed",
            send_once=send_once,
            definitive_no_effect=lambda _error: False,
        )

        self.assertEqual(result, evidence)
        send_once.assert_not_awaited()
        self.assertEqual([call[0] for call in writer.calls], ["plan"])

    async def test_unknown_notice_is_confirmed_from_exact_bot_authored_history(self):
        writer = FakeWriter(state="OUTCOME_UNKNOWN")
        content = "🟢 Order #41 completed"
        channel = FakeChannel(messages=[
            SimpleNamespace(
                id=987654321,
                author=SimpleNamespace(id=777),
                content=content,
            )
        ])
        send_once = AsyncMock()

        result = await send_order_completion_notice(
            writer,
            order_id=41,
            channel=channel,
            bot_user_id=777,
            content=content,
            send_once=send_once,
            definitive_no_effect=lambda _error: False,
        )

        self.assertEqual(result["message_id"], "987654321")
        self.assertTrue(result["reconciled"])
        send_once.assert_not_awaited()
        self.assertEqual(channel.history_calls, [100])
        self.assertEqual([call[0] for call in writer.calls], ["plan", "observe"])
        self.assertEqual(writer.calls[-1][1]["observation_state"], "CONFIRMED")

    async def test_negative_history_lookup_blocks_a_second_notice(self):
        writer = FakeWriter(state="SUBMISSION_POSSIBLE")
        channel = FakeChannel()
        send_once = AsyncMock()

        with self.assertRaises(ProviderOperationRecoveryRequired):
            await send_order_completion_notice(
                writer,
                order_id=41,
                channel=channel,
                bot_user_id=777,
                content="🟢 Order #41 completed",
                send_once=send_once,
                definitive_no_effect=lambda _error: False,
            )

        send_once.assert_not_awaited()
        self.assertEqual(channel.history_calls, [100])
        self.assertEqual([call[0] for call in writer.calls], ["plan"])

    async def test_history_error_keeps_notice_unresolved(self):
        writer = FakeWriter(state="OUTCOME_UNKNOWN")
        channel = FakeChannel(history_error=TimeoutError("history unavailable"))
        send_once = AsyncMock()

        with self.assertRaises(ProviderOperationRecoveryRequired):
            await send_order_completion_notice(
                writer,
                order_id=41,
                channel=channel,
                bot_user_id=777,
                content="🟢 Order #41 completed",
                send_once=send_once,
                definitive_no_effect=lambda _error: False,
            )

        send_once.assert_not_awaited()
        self.assertEqual(writer.state, "OUTCOME_UNKNOWN")

    async def test_definitive_discord_rejection_is_recorded_without_effect(self):
        writer = FakeWriter()
        channel = FakeChannel()
        send_once = AsyncMock(side_effect=PermissionError("forbidden"))

        with self.assertRaises(ProviderOperationRejectedNoEffect):
            await send_order_completion_notice(
                writer,
                order_id=41,
                channel=channel,
                bot_user_id=777,
                content="🟢 Order #41 completed",
                send_once=send_once,
                definitive_no_effect=lambda error: isinstance(error, PermissionError),
            )

        self.assertEqual(writer.state, "REJECTED_NO_EFFECT")
        self.assertEqual(writer.calls[-1][1]["observation_state"], "REJECTED_NO_EFFECT")


    async def test_database_confirmation_error_recovers_from_exact_discord_history_without_resend(self):
        class FailOnceWriter(FakeWriter):
            def __init__(self):
                super().__init__()
                self.fail_confirmation_once = True

            async def observe_provider_operation(self, **kwargs):
                self.calls.append(("observe", kwargs))
                if self.fail_confirmation_once:
                    self.fail_confirmation_once = False
                    raise OrderLeasePersistenceUncertain("database confirmation acknowledgement lost")
                self.state = kwargs["observation_state"]
                self.result = kwargs["evidence"]

        writer = FailOnceWriter()
        content = "🟢 Order #41 completed"
        channel = FakeChannel()
        send_calls = []

        async def send_once(message_content, nonce):
            send_calls.append((message_content, nonce))
            channel.messages.append(
                SimpleNamespace(
                    id=987654321,
                    author=SimpleNamespace(id=777),
                    content=message_content,
                )
            )
            return {"message_id": "987654321", "channel_id": "123"}

        with self.assertRaises(ProviderOperationRecoveryRequired):
            await send_order_completion_notice(
                writer,
                order_id=41,
                channel=channel,
                bot_user_id=777,
                content=content,
                send_once=send_once,
                definitive_no_effect=lambda _error: False,
            )

        self.assertEqual(writer.state, "SUBMISSION_POSSIBLE")
        self.assertEqual(len(send_calls), 1)
        self.assertEqual([call[0] for call in writer.calls], ["plan", "authorize", "observe"])

        # A successor worker finds the exact bot-authored message in history,
        # confirms the ledger, and never sends the completion notice again.
        result = await send_order_completion_notice(
            writer,
            order_id=41,
            channel=channel,
            bot_user_id=777,
            content=content,
            send_once=send_once,
            definitive_no_effect=lambda _error: False,
            history_limit=None,
        )

        self.assertEqual(result["message_id"], "987654321")
        self.assertTrue(result["reconciled"])
        self.assertEqual(writer.state, "CONFIRMED")
        self.assertEqual(channel.history_calls, [None])
        self.assertEqual(len(send_calls), 1)
        self.assertEqual(
            [call[0] for call in writer.calls],
            ["plan", "authorize", "observe", "plan", "observe"],
        )

    def test_nonce_is_stable_and_within_discord_limit(self):
        first = completion_notice_nonce(order_id=41, channel_id=123)
        second = completion_notice_nonce(order_id=41, channel_id=123)
        self.assertEqual(first, second)
        self.assertEqual(len(first), 25)


if __name__ == "__main__":
    unittest.main()
