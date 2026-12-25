import asyncio
import unittest
from types import SimpleNamespace

from discord_intake_recovery import (
    DiscordIntakeRecoveryUnresolved,
    find_first_client_task,
    find_next_client_message,
    wait_for_next_client_message,
)


THREAD_ID = 345678901234567890
PARENT_ID = 123456789012345678
CLIENT_ID = 234567890123456789
CURSOR_ID = 345678901234567800


class FakeThread:
    def __init__(self, messages=(), *, thread_id=THREAD_ID, parent_id=PARENT_ID, error=None):
        self.id = thread_id
        self.parent_id = parent_id
        self.messages = list(messages)
        self.error = error
        self.history_calls = []

    async def history(self, *, limit, oldest_first):
        self.history_calls.append((limit, oldest_first))
        if self.error is not None:
            raise self.error
        for message in self.messages:
            yield message


def message(message_id, author_id, *, bot=False, channel_id=THREAD_ID, content="text"):
    return SimpleNamespace(
        id=message_id,
        author=SimpleNamespace(id=author_id, bot=bot),
        channel=SimpleNamespace(id=channel_id),
        content=content,
    )


class DiscordIntakeRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_finds_earliest_exact_client_message_after_cursor(self):
        first = message(CURSOR_ID + 10, CLIENT_ID, content="first task")
        second = message(CURSOR_ID + 20, CLIENT_ID, content="later message")
        thread = FakeThread([
            message(CURSOR_ID - 1, CLIENT_ID, content="old message"),
            message(CURSOR_ID + 1, 999, content="other author"),
            message(CURSOR_ID + 2, CLIENT_ID, bot=True, content="bot message"),
            message(CURSOR_ID + 3, CLIENT_ID, channel_id=PARENT_ID, content="wrong channel"),
            first,
            second,
        ])

        result = await find_next_client_message(
            thread,
            expected_thread_id=THREAD_ID,
            expected_parent_channel_id=PARENT_ID,
            client_id=CLIENT_ID,
            after_message_id=CURSOR_ID,
        )

        self.assertEqual(result.status, "found")
        self.assertIs(result.message, first)
        self.assertEqual(thread.history_calls, [(None, True)])

    async def test_first_task_uses_source_message_as_cursor(self):
        task = message(CURSOR_ID + 1, CLIENT_ID, content="build a Discord bot")
        thread = FakeThread([task])

        result = await find_first_client_task(
            thread,
            expected_thread_id=THREAD_ID,
            expected_parent_channel_id=PARENT_ID,
            client_id=CLIENT_ID,
            source_message_id=CURSOR_ID,
        )

        self.assertEqual(result.status, "found")
        self.assertIs(result.message, task)

    async def test_exhaustive_history_without_reply_returns_absent(self):
        thread = FakeThread([
            message(CURSOR_ID + 1, 999),
            message(CURSOR_ID + 2, CLIENT_ID, bot=True),
        ])

        result = await find_next_client_message(
            thread,
            expected_thread_id=THREAD_ID,
            expected_parent_channel_id=PARENT_ID,
            client_id=CLIENT_ID,
            after_message_id=CURSOR_ID,
        )

        self.assertEqual(result.status, "absent")
        self.assertIsNone(result.message)

    async def test_wrong_thread_or_parent_is_unresolved_before_history(self):
        thread = FakeThread(thread_id=THREAD_ID + 1)

        result = await find_next_client_message(
            thread,
            expected_thread_id=THREAD_ID,
            expected_parent_channel_id=PARENT_ID,
            client_id=CLIENT_ID,
            after_message_id=CURSOR_ID,
        )

        self.assertEqual(result.status, "unresolved")
        self.assertEqual(result.reason, "thread_identity_mismatch")
        self.assertEqual(thread.history_calls, [])

    async def test_wrong_parent_channel_is_unresolved_before_history(self):
        thread = FakeThread(parent_id=PARENT_ID + 1)

        result = await find_next_client_message(
            thread,
            expected_thread_id=THREAD_ID,
            expected_parent_channel_id=PARENT_ID,
            client_id=CLIENT_ID,
            after_message_id=CURSOR_ID,
        )

        self.assertEqual(result.status, "unresolved")
        self.assertEqual(result.reason, "thread_identity_mismatch")
        self.assertEqual(thread.history_calls, [])

    async def test_invalid_or_boolean_snowflakes_fail_closed(self):
        thread = FakeThread()
        for client_id, cursor in ((True, CURSOR_ID), (CLIENT_ID, False), (CLIENT_ID, 0), (0, CURSOR_ID)):
            with self.subTest(client_id=client_id, cursor=cursor):
                result = await find_next_client_message(
                    thread,
                    expected_thread_id=THREAD_ID,
                    expected_parent_channel_id=PARENT_ID,
                    client_id=client_id,
                    after_message_id=cursor,
                )
                self.assertEqual(result.status, "unresolved")
        self.assertEqual(thread.history_calls, [])

    async def test_history_error_is_unresolved_not_absent(self):
        thread = FakeThread(error=TimeoutError("history unavailable"))

        with self.assertRaises(DiscordIntakeRecoveryUnresolved):
            await find_next_client_message(
                thread,
                expected_thread_id=THREAD_ID,
                expected_parent_channel_id=PARENT_ID,
                client_id=CLIENT_ID,
                after_message_id=CURSOR_ID,
            )

    async def test_missing_history_method_is_unresolved(self):
        thread = SimpleNamespace(id=THREAD_ID, parent_id=PARENT_ID)

        result = await find_next_client_message(
            thread,
            expected_thread_id=THREAD_ID,
            expected_parent_channel_id=PARENT_ID,
            client_id=CLIENT_ID,
            after_message_id=CURSOR_ID,
        )

        self.assertEqual(result.status, "unresolved")
        self.assertEqual(result.reason, "thread_history_unavailable")


    async def test_bot_question_recovery_skips_identical_message_before_cursor(self):
        old_question = message(CURSOR_ID - 10, 777, bot=True, content="Which commands?")
        current_question = message(CURSOR_ID + 10, 777, bot=True, content="Which commands?")
        thread = FakeThread([old_question, current_question])
        from discord_intake_recovery import find_bot_message_after_cursor

        result = await find_bot_message_after_cursor(
            thread,
            expected_thread_id=THREAD_ID,
            bot_id=777,
            after_message_id=CURSOR_ID,
            content="Which commands?",
        )
        self.assertEqual(result.status, "found")
        self.assertIs(result.message, current_question)

    async def test_bot_question_recovery_does_not_adopt_old_duplicate(self):
        old_question = message(CURSOR_ID - 10, 777, bot=True, content="Which commands?")
        thread = FakeThread([old_question])
        from discord_intake_recovery import find_bot_message_after_cursor

        result = await find_bot_message_after_cursor(
            thread,
            expected_thread_id=THREAD_ID,
            bot_id=777,
            after_message_id=CURSOR_ID,
            content="Which commands?",
        )
        self.assertEqual(result.status, "absent")
        self.assertIsNone(result.message)

    async def test_bot_question_recovery_requires_exact_author_and_channel(self):
        wrong_author = message(CURSOR_ID + 1, 778, bot=True, content="Which commands?")
        wrong_channel = message(CURSOR_ID + 2, 777, bot=True, channel_id=PARENT_ID, content="Which commands?")
        thread = FakeThread([wrong_author, wrong_channel])
        from discord_intake_recovery import find_bot_message_after_cursor

        result = await find_bot_message_after_cursor(
            thread,
            expected_thread_id=THREAD_ID,
            bot_id=777,
            after_message_id=CURSOR_ID,
            content="Which commands?",
        )
        self.assertEqual(result.status, "absent")
        self.assertIsNone(result.message)

    async def test_bot_question_recovery_history_error_is_unresolved(self):
        thread = FakeThread(error=TimeoutError("history unavailable"))
        from discord_intake_recovery import find_bot_message_after_cursor

        with self.assertRaises(DiscordIntakeRecoveryUnresolved):
            await find_bot_message_after_cursor(
                thread,
                expected_thread_id=THREAD_ID,
                bot_id=777,
                after_message_id=CURSOR_ID,
                content="Which commands?",
            )



class FakeBot:
    def __init__(self, *, message_result=None, error=None):
        self.message_result = message_result
        self.error = error
        self.started = asyncio.Event()
        self.cancelled = False

    async def wait_for(self, event, *, check, timeout):
        self.started.set()
        try:
            if self.error is not None:
                raise self.error
            if self.message_result is not None:
                if not check(self.message_result):
                    raise AssertionError("fake event message failed the supplied check")
                return self.message_result
            await asyncio.Future()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


class DiscordIntakeWaitRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_history_message_wins_and_live_listener_is_cancelled(self):
        existing = message(CURSOR_ID + 1, CLIENT_ID, content="persisted task")
        thread = FakeThread([existing])
        bot = FakeBot()

        result = await wait_for_next_client_message(
            bot,
            thread,
            expected_thread_id=THREAD_ID,
            expected_parent_channel_id=PARENT_ID,
            client_id=CLIENT_ID,
            after_message_id=CURSOR_ID,
            timeout=30,
        )

        self.assertEqual(result.status, "found")
        self.assertIs(result.message, existing)
        self.assertTrue(bot.cancelled)

    async def test_live_event_covers_message_arriving_during_history_scan(self):
        arriving = message(CURSOR_ID + 2, CLIENT_ID, content="arrived while scanning")
        thread = FakeThread([])
        bot = FakeBot(message_result=arriving)

        result = await wait_for_next_client_message(
            bot,
            thread,
            expected_thread_id=THREAD_ID,
            expected_parent_channel_id=PARENT_ID,
            client_id=CLIENT_ID,
            after_message_id=CURSOR_ID,
            timeout=30,
        )

        self.assertEqual(result.status, "found")
        self.assertIs(result.message, arriving)
        self.assertEqual(result.reason, "live_client_message")

    async def test_timeout_is_not_reported_as_history_absence(self):
        thread = FakeThread([])
        bot = FakeBot(error=asyncio.TimeoutError())

        result = await wait_for_next_client_message(
            bot,
            thread,
            expected_thread_id=THREAD_ID,
            expected_parent_channel_id=PARENT_ID,
            client_id=CLIENT_ID,
            after_message_id=CURSOR_ID,
            timeout=0.01,
        )

        self.assertEqual(result.status, "timeout")
        self.assertEqual(result.reason, "client_message_wait_timeout")

    async def test_non_finite_timeout_is_unresolved(self):
        for timeout in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(timeout=timeout):
                result = await wait_for_next_client_message(
                    FakeBot(),
                    FakeThread([]),
                    expected_thread_id=THREAD_ID,
                    expected_parent_channel_id=PARENT_ID,
                    client_id=CLIENT_ID,
                    after_message_id=CURSOR_ID,
                    timeout=timeout,
                )
                self.assertEqual(result.status, "unresolved")
                self.assertEqual(result.reason, "invalid_timeout")

    async def test_live_listener_failure_is_unresolved(self):
        thread = FakeThread([])
        bot = FakeBot(error=RuntimeError("gateway listener failed"))

        with self.assertRaises(DiscordIntakeRecoveryUnresolved):
            await wait_for_next_client_message(
                bot,
                thread,
                expected_thread_id=THREAD_ID,
                expected_parent_channel_id=PARENT_ID,
                client_id=CLIENT_ID,
                after_message_id=CURSOR_ID,
                timeout=30,
            )

    async def test_history_failure_cancels_registered_listener(self):
        thread = FakeThread(error=TimeoutError("history unavailable"))
        bot = FakeBot()

        with self.assertRaises(DiscordIntakeRecoveryUnresolved):
            await wait_for_next_client_message(
                bot,
                thread,
                expected_thread_id=THREAD_ID,
                expected_parent_channel_id=PARENT_ID,
                client_id=CLIENT_ID,
                after_message_id=CURSOR_ID,
                timeout=30,
            )

        self.assertTrue(bot.cancelled)


if __name__ == "__main__":
    unittest.main()
