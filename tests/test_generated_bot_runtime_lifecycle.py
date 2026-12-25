import ast
import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace
import unittest


FIXTURE = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "order_1049"
    / "main.py"
)


class FakeHealthRunner:
    def __init__(self, events):
        self.events = events

    async def cleanup(self):
        self.events.append("health_cleanup")


class FakeCommandTree:
    def __init__(self, events, *, fail_sync=False):
        self.events = events
        self.fail_sync = fail_sync
        self.commands = [SimpleNamespace(name="ping")]

    def get_command(self, name):
        return None

    def copy_global_to(self, *, guild):
        self.events.append(("copy_global_to", guild.id))

    async def sync(self, *, guild):
        self.events.append(("sync", guild.id))
        if self.fail_sync:
            raise RuntimeError("simulated command registration failure")
        return list(self.commands)

    def get_commands(self, *, guild):
        return list(self.commands)


class FakeBot:
    def __init__(self, events, *, fail_sync=False):
        self.events = events
        self.tree = FakeCommandTree(events, fail_sync=fail_sync)
        self.guilds = [SimpleNamespace(id=123, name="test-guild")]
        self.user = SimpleNamespace(id=456, name="test-bot")
        self.handlers = {}

    def event(self, function):
        self.handlers[function.__name__] = function
        return function

    async def start(self, token, *, reconnect):
        self.events.append(("bot_start", token, reconnect))
        # discord.py dispatches event handlers in a background task and
        # routes ordinary exceptions to on_error; they do not propagate
        # through Client.start() to the caller.
        try:
            await self.handlers["on_ready"]()
        except Exception as error:
            self.events.append(("event_error", type(error).__name__, str(error)))


class GeneratedBotRuntimeLifecycleTests(unittest.TestCase):
    def load_runtime(self, *, token="test-only-not-a-real-token", fail_sync=False):
        source = FIXTURE.read_text(encoding="utf-8")
        parsed = ast.parse(source, filename=str(FIXTURE))
        selected = [
            node for node in parsed.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name in {"sync_guild_commands", "on_ready", "main"}
        ]
        names = {node.name for node in selected}
        self.assertEqual(names, {"sync_guild_commands", "on_ready", "main"})

        module = ast.Module(
            body=[
                ast.ImportFrom(
                    module="__future__",
                    names=[ast.alias(name="annotations")],
                    level=0,
                ),
                *selected,
            ],
            type_ignores=[],
        )
        events = []
        bot = FakeBot(events, fail_sync=fail_sync)
        runner = FakeHealthRunner(events)

        async def start_health_server():
            events.append("health_start")
            return runner

        namespace = {
            "asyncio": asyncio,
            "logging": logging,
            "os": SimpleNamespace(getenv=lambda name, default=None: token if name == "DISCORD_TOKEN" else default),
            "discord": SimpleNamespace(HTTPException=type("HTTPException", (Exception,), {})),
            "bot": bot,
            "GROQ_MODEL": "test-model",
            "start_health_server": start_health_server,
            "commands_synced": False,
            "discord_ready": False,
        }
        exec(compile(ast.fix_missing_locations(module), str(FIXTURE), "exec"), namespace)
        return namespace, events

    def test_normal_main_runs_health_then_gateway_then_ready_and_cleanup(self):
        namespace, events = self.load_runtime()

        asyncio.run(namespace["main"]())

        self.assertEqual(events[0], "health_start")
        self.assertEqual(events[1], ("bot_start", "test-only-not-a-real-token", True))
        self.assertIn(("copy_global_to", 123), events)
        self.assertIn(("sync", 123), events)
        self.assertEqual(events[-1], "health_cleanup")
        self.assertTrue(namespace["commands_synced"])
        self.assertTrue(namespace["discord_ready"])

    def test_command_registration_failure_is_swallowed_by_event_dispatch_and_keeps_not_ready(self):
        namespace, events = self.load_runtime(fail_sync=True)

        # Model discord.py's event dispatch boundary: the on_ready exception
        # is reported as an event error, not raised through bot.start().
        asyncio.run(namespace["main"]())

        self.assertEqual(events[0], "health_start")
        self.assertIn(
            ("event_error", "RuntimeError", "simulated command registration failure"),
            events,
        )
        self.assertEqual(events[-1], "health_cleanup")
        self.assertFalse(namespace["commands_synced"])
        self.assertFalse(namespace["discord_ready"])

    def test_missing_token_fails_before_health_server_or_gateway(self):
        namespace, events = self.load_runtime(token=None)

        with self.assertRaisesRegex(RuntimeError, "DISCORD_TOKEN is required"):
            asyncio.run(namespace["main"]())

        self.assertEqual(events, [])


if __name__ == "__main__":
    unittest.main()
