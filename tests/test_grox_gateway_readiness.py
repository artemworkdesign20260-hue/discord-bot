import ast
import asyncio
from pathlib import Path
import unittest


class FakeTree:
    def __init__(self, error=None):
        self.error = error

    async def sync(self):
        if self.error is not None:
            raise self.error
        return [object()]

    def get_commands(self):
        return [object()]


class FakeBot:
    def __init__(self, error=None):
        self.tree = FakeTree(error)
        self.user = type("User", (), {"id": 123456789012345678, "__str__": lambda self: "Grox#0001"})()

    def event(self, function):
        return function


def load_gateway_handlers(sync_error=None):
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    selected = [
        node for node in tree.body
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
        and node.name in {"on_ready", "on_resumed", "schedule_recovered_order_verification", "run_recovered_order_verification_with_retries"}
    ]
    if len(selected) != 4:
        raise AssertionError("Expected recovery retry runner, scheduler, on_ready, and on_resumed handlers.")

    module = ast.Module(body=selected, type_ignores=[])
    namespace = {
        "asyncio": asyncio,
        "discord_ready": False,
        "shutdown_requested": False,
        "application_commands_synced": False,
        "bot": FakeBot(sync_error),
        "GROQ_MODEL": "test-model",
        "CLIENT_CHANNEL_ID": 123,
        "GITHUB_TOKEN": "configured",
        "GITHUB_REPO": "owner/repo",
        "RENDER_API_KEY": "configured",
        "db_pool": object(),
        "recovered_order_verification_task": None,
        "order_tasks": set(),
        "verify_recovered_render_orders": lambda: asyncio.sleep(0),
        "sync_application_commands_with_retry": lambda sync: sync(),
        "validate_application_command_sync": lambda commands, synced, tree=None: len(synced),
        "RECOVERED_ORDER_VERIFY_MAX_ATTEMPTS": 3,
        "RECOVERED_ORDER_VERIFY_RETRY_DELAYS": (60, 300),
    }
    exec(compile(ast.fix_missing_locations(module), str(source_path), "exec"), namespace)
    return namespace


class GroxGatewayReadinessTests(unittest.TestCase):
    def test_on_ready_opens_readiness_only_after_successful_command_sync(self):
        namespace = load_gateway_handlers()

        async def run():
            await namespace["on_ready"]()
            task = namespace["recovered_order_verification_task"]
            self.assertIsNotNone(task)
            await task

        asyncio.run(run())
        self.assertTrue(namespace["application_commands_synced"])
        self.assertTrue(namespace["discord_ready"])

    def test_on_ready_keeps_readiness_closed_when_command_sync_fails(self):
        namespace = load_gateway_handlers(RuntimeError("Discord sync failed"))
        asyncio.run(namespace["on_ready"]())

        self.assertFalse(namespace["application_commands_synced"])
        self.assertFalse(namespace["discord_ready"])

    def test_on_resumed_does_not_open_readiness_before_command_sync(self):
        namespace = load_gateway_handlers(RuntimeError("Discord sync failed"))
        asyncio.run(namespace["on_resumed"]())

        self.assertFalse(namespace["discord_ready"])

    def test_on_resumed_restores_readiness_and_schedules_recovery(self):
        namespace = load_gateway_handlers()
        # This test isolates recovery scheduling from command-sync behavior.
        namespace["application_commands_synced"] = True

        async def run():
            await namespace["on_resumed"]()
            task = namespace["recovered_order_verification_task"]
            self.assertIsNotNone(task)
            self.assertIn(task, namespace["order_tasks"])
            await task

        asyncio.run(run())
        self.assertTrue(namespace["discord_ready"])

    def test_on_resumed_does_not_duplicate_running_recovery_task(self):
        namespace = load_gateway_handlers()
        namespace["application_commands_synced"] = True
        started = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def verification():
            calls.append(True)
            started.set()
            await release.wait()

        namespace["verify_recovered_render_orders"] = verification

        async def run():
            await namespace["on_resumed"]()
            first = namespace["recovered_order_verification_task"]
            self.assertIsNotNone(first)
            try:
                # A scheduling regression must fail this test, not hang the
                # entire unittest discovery process indefinitely.
                await asyncio.wait_for(started.wait(), timeout=1)
                await namespace["on_resumed"]()
                self.assertIs(namespace["recovered_order_verification_task"], first)
                self.assertEqual(len(calls), 1)
            finally:
                # Always open the gate so a failed assertion cannot leave the
                # recovery task blocked while asyncio.run shuts down.
                release.set()
            await asyncio.wait_for(first, timeout=1)

        asyncio.run(run())
        self.assertTrue(namespace["discord_ready"])


if __name__ == "__main__":
    unittest.main()
