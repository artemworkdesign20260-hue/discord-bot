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
        and node.name in {"on_ready", "on_resumed", "_on_recovered_order_verification_done", "schedule_recovered_order_verification", "run_recovered_order_verification_with_retries"}
    ]
    if len(selected) != 5:
        raise AssertionError("Expected recovery retry runner, completion callback, scheduler, on_ready, and on_resumed handlers.")

    module = ast.Module(body=selected, type_ignores=[])
    namespace = {
        "asyncio": asyncio,
        "discord_ready": False,
        "application_commands_synced": False,
        "bot": FakeBot(sync_error),
        "GROQ_MODEL": "test-model",
        "CLIENT_CHANNEL_ID": 123,
        "GITHUB_TOKEN": "configured",
        "GITHUB_REPO": "owner/repo",
        "RENDER_API_KEY": "configured",
        "db_pool": object(),
        "recovered_order_verification_task": None,
        "recovered_order_verification_requested": False,
        "order_tasks": set(),
        "recover_uncertain_github_publications": lambda: asyncio.sleep(0, result=False),
        "recover_interrupted_sandbox_checkpoints": lambda: asyncio.sleep(0, result=False),
        "recover_unlinked_render_services": lambda: asyncio.sleep(0, result=False),
        "verify_recovered_render_orders": lambda: asyncio.sleep(0),
        "RECOVERED_ORDER_VERIFY_MAX_ATTEMPTS": 6,
        "RECOVERED_ORDER_VERIFY_RETRY_DELAYS": (60, 300, 900, 1800, 3600),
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
        namespace = load_gateway_handlers()
        asyncio.run(namespace["on_resumed"]())

        self.assertFalse(namespace["discord_ready"])

    def test_on_resumed_restores_readiness_and_schedules_recovery(self):
        namespace = load_gateway_handlers()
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
            await started.wait()
            await namespace["on_resumed"]()
            self.assertIs(namespace["recovered_order_verification_task"], first)
            self.assertEqual(len(calls), 1)
            release.set()
            await first

        asyncio.run(run())
        self.assertTrue(namespace["discord_ready"])


    def test_github_publication_recovery_retries_after_transient_failure(self):
        namespace = load_gateway_handlers()
        namespace["discord_ready"] = True
        namespace["RECOVERED_ORDER_VERIFY_MAX_ATTEMPTS"] = 2
        namespace["RECOVERED_ORDER_VERIFY_RETRY_DELAYS"] = (0,)
        calls = []

        async def recover_github_publication():
            calls.append(True)
            if len(calls) == 1:
                raise RuntimeError("temporary verification failure")
            return False

        namespace["recover_uncertain_github_publications"] = recover_github_publication
        asyncio.run(namespace["run_recovered_order_verification_with_retries"]())

        self.assertEqual(len(calls), 2)

if __name__ == "__main__":
    unittest.main()
