import asyncio
import unittest

from discord_command_sync import sync_application_commands_with_retry


class FakeHTTPError(Exception):
    def __init__(self, status, retry_after=None):
        super().__init__(f"HTTP {status}")
        self.status = status
        self.retry_after = retry_after


class DiscordCommandSyncRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_transient_http_error_retries_then_succeeds(self):
        calls = []
        delays = []

        async def sync():
            calls.append("sync")
            if len(calls) == 1:
                raise FakeHTTPError(429, retry_after=99)
            return ["command"]

        async def sleep(delay):
            delays.append(delay)

        result = await sync_application_commands_with_retry(sync, sleep=sleep)

        self.assertEqual(result, ["command"])
        self.assertEqual(calls, ["sync", "sync"])
        self.assertEqual(delays, [15.0])

    async def test_transient_server_errors_use_bounded_exponential_backoff(self):
        calls = []
        delays = []

        async def sync():
            calls.append("sync")
            if len(calls) < 3:
                raise FakeHTTPError(503)
            return []

        async def sleep(delay):
            delays.append(delay)

        result = await sync_application_commands_with_retry(sync, sleep=sleep)

        self.assertEqual(result, [])
        self.assertEqual(len(calls), 3)
        self.assertEqual(delays, [2.0, 4.0])

    async def test_terminal_http_error_is_not_retried(self):
        calls = []

        async def sync():
            calls.append("sync")
            raise FakeHTTPError(403)

        with self.assertRaises(FakeHTTPError):
            await sync_application_commands_with_retry(sync, sleep=asyncio.sleep)

        self.assertEqual(calls, ["sync"])

    async def test_last_transient_failure_is_propagated(self):
        calls = []
        delays = []

        async def sync():
            calls.append("sync")
            raise FakeHTTPError(500)

        async def sleep(delay):
            delays.append(delay)

        with self.assertRaises(FakeHTTPError):
            await sync_application_commands_with_retry(sync, sleep=sleep)

        self.assertEqual(len(calls), 3)
        self.assertEqual(delays, [2.0, 4.0])

    async def test_cancellation_is_never_retried(self):
        calls = []

        async def sync():
            calls.append("sync")
            raise asyncio.CancelledError()

        with self.assertRaises(asyncio.CancelledError):
            await sync_application_commands_with_retry(sync)

        self.assertEqual(calls, ["sync"])

    async def test_invalid_attempt_limit_fails_before_sync(self):
        calls = []

        async def sync():
            calls.append("sync")

        with self.assertRaises(ValueError):
            await sync_application_commands_with_retry(sync, max_attempts=0)

        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
