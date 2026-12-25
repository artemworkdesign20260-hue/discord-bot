import asyncio
import unittest

from types import SimpleNamespace

from discord_command_sync import (
    sync_application_commands_with_retry,
    validate_application_command_sync,
)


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


class FakeLocalCommand:
    def __init__(self, payload):
        self.payload = payload

    def to_dict(self, tree):
        return self.payload


class FakeSyncedCommand:
    def __init__(self, payload):
        self.payload = payload

    def to_dict(self):
        return self.payload


class DiscordApplicationCommandValidationTests(unittest.TestCase):
    def setUp(self):
        self.tree = object()
        self.command = {
            "name": "ping",
            "description": "Check bot status",
            "type": 1,
            "options": [
                {"name": "target", "description": "Target user", "type": 6, "required": False}
            ],
            "contexts": [0, 1, 2],
            "integration_types": [0, 1],
            "nsfw": False,
            "default_member_permissions": None,
            "dm_permission": True,
        }

    def validate(self, expected, synced):
        return validate_application_command_sync(expected, synced, tree=self.tree)

    def test_exact_full_command_metadata_is_accepted(self):
        expected = [FakeLocalCommand(self.command)]
        remote_command = FakeSyncedCommand({
            key: value for key, value in self.command.items()
            if key not in {"nsfw", "default_member_permissions", "dm_permission"}
        })
        remote_command.nsfw = False
        remote_command.dm_permission = True
        remote_command.default_member_permissions = None
        self.assertEqual(self.validate(expected, [remote_command]), 1)

    def test_empty_local_command_set_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "No valid local"):
            self.validate([], [])

    def test_empty_discord_response_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "metadata mismatch"):
            self.validate([FakeLocalCommand(self.command)], [])

    def test_description_mismatch_is_rejected(self):
        synced = dict(self.command)
        synced["description"] = "Different description"
        with self.assertRaisesRegex(RuntimeError, "metadata mismatch"):
            self.validate([FakeLocalCommand(self.command)], [FakeSyncedCommand(synced)])

    def test_option_schema_mismatch_is_rejected(self):
        synced = dict(self.command)
        synced["options"] = [{"name": "other", "description": "Other", "type": 3, "required": True}]
        with self.assertRaisesRegex(RuntimeError, "metadata mismatch"):
            self.validate([FakeLocalCommand(self.command)], [FakeSyncedCommand(synced)])

    def test_context_or_installation_mismatch_is_rejected(self):
        synced = dict(self.command)
        synced["contexts"] = [0]
        with self.assertRaisesRegex(RuntimeError, "metadata mismatch"):
            self.validate([FakeLocalCommand(self.command)], [FakeSyncedCommand(synced)])
        synced = dict(self.command)
        synced["integration_types"] = [0]
        with self.assertRaisesRegex(RuntimeError, "metadata mismatch"):
            self.validate([FakeLocalCommand(self.command)], [FakeSyncedCommand(synced)])

    def test_duplicate_names_with_different_types_are_not_collapsed(self):
        local = [
            FakeLocalCommand({**self.command, "type": 1}),
            FakeLocalCommand({**self.command, "type": 2, "options": []}),
        ]
        synced = [
            FakeSyncedCommand({**self.command, "type": 1}),
            FakeSyncedCommand({**self.command, "type": 2, "options": []}),
        ]
        self.assertEqual(self.validate(local, synced), 2)

    def test_invalid_command_metadata_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "invalid type"):
            self.validate(
                [FakeLocalCommand({**self.command, "type": "slash"})],
                [FakeSyncedCommand(self.command)],
            )
        with self.assertRaisesRegex(RuntimeError, "serializable metadata"):
            self.validate([object()], [FakeSyncedCommand(self.command)])



    def test_safety_and_permission_metadata_mismatch_is_rejected(self):
        expected = [FakeLocalCommand(self.command)]
        remote = {
            key: value for key, value in self.command.items()
            if key not in {"nsfw", "default_member_permissions"}
        }
        remote_command = FakeSyncedCommand(remote)
        remote_command.nsfw = True
        remote_command.dm_permission = True
        remote_command.default_member_permissions = None
        with self.assertRaisesRegex(RuntimeError, "metadata mismatch"):
            self.validate(expected, [remote_command])

    def test_remote_permission_attributes_are_normalized(self):
        expected = [FakeLocalCommand(self.command)]
        remote = {
            key: value for key, value in self.command.items()
            if key not in {"nsfw", "default_member_permissions", "dm_permission"}
        }
        remote_command = FakeSyncedCommand(remote)
        remote_command.nsfw = False
        remote_command.dm_permission = True
        remote_command.default_member_permissions = None
        self.assertEqual(self.validate(expected, [remote_command]), 1)


    def test_remote_discord_default_option_fields_match_local_omissions(self):
        expected = [FakeLocalCommand(self.command)]
        remote = {
            key: value for key, value in self.command.items()
            if key not in {"nsfw", "default_member_permissions"}
        }
        remote["options"] = [{
            **self.command["options"][0],
            "choices": [],
            "channel_types": [],
            "min_value": None,
            "max_value": None,
            "min_length": None,
            "max_length": None,
            "autocomplete": False,
            "options": [],
        }]
        remote_command = FakeSyncedCommand(remote)
        remote_command.nsfw = False
        remote_command.dm_permission = True
        remote_command.default_member_permissions = None
        self.assertEqual(self.validate(expected, [remote_command]), 1)


    def test_remote_null_permission_metadata_matches_local_default(self):
        expected = [FakeLocalCommand(self.command)]
        remote = {
            key: value for key, value in self.command.items()
            if key not in {"nsfw", "default_member_permissions", "dm_permission"}
        }
        remote_command = FakeSyncedCommand(remote)
        remote_command.nsfw = False
        remote_command.dm_permission = True
        remote_command.default_member_permissions = None
        self.assertEqual(self.validate(expected, [remote_command]), 1)

if __name__ == "__main__":
    unittest.main()
