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
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name in {"on_ready", "on_resumed"}
    ]
    if len(selected) != 2:
        raise AssertionError("Expected on_ready and on_resumed handlers.")

    module = ast.Module(body=selected, type_ignores=[])
    namespace = {
        "discord_ready": False,
        "application_commands_synced": False,
        "bot": FakeBot(sync_error),
        "GROQ_MODEL": "test-model",
        "CLIENT_CHANNEL_ID": 123,
        "GITHUB_TOKEN": "configured",
        "GITHUB_REPO": "owner/repo",
        "RENDER_API_KEY": "configured",
    }
    exec(compile(ast.fix_missing_locations(module), str(source_path), "exec"), namespace)
    return namespace


class GroxGatewayReadinessTests(unittest.TestCase):
    def test_on_ready_opens_readiness_only_after_successful_command_sync(self):
        namespace = load_gateway_handlers()
        asyncio.run(namespace["on_ready"]())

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

    def test_on_resumed_restores_readiness_after_prior_successful_sync(self):
        namespace = load_gateway_handlers()
        namespace["application_commands_synced"] = True
        asyncio.run(namespace["on_resumed"]())

        self.assertTrue(namespace["discord_ready"])


if __name__ == "__main__":
    unittest.main()
