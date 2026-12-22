import ast
import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from order_admission import maintenance_mode_blocks_orders


class FakeBot:
    def __init__(self):
        self.processed_commands = 0

    async def process_commands(self, message):
        self.processed_commands += 1


class FakeMessage:
    def __init__(self):
        self.author = type("Author", (), {"bot": False, "id": 123})()
        self.channel = type("Channel", (), {"id": 456})()
        self.content = "build a Discord bot"
        self.replies = []

    async def reply(self, content):
        self.replies.append(content)


def load_on_message_handler():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    handler = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "on_message"
    )
    handler = ast.fix_missing_locations(
        ast.Module(body=[ast.AsyncFunctionDef(
            name=handler.name,
            args=handler.args,
            body=handler.body,
            decorator_list=[],
            returns=None,
            type_comment=None,
        )], type_ignores=[])
    )
    namespace = {
        "asyncio": asyncio,
        "discord": SimpleNamespace(Message=object),
        "os": os,
        "bot": FakeBot(),
        "GROX_OWNER_ID": 123,
        "CLIENT_CHANNEL_ID": 456,
        "shutdown_requested": False,
        "is_order_message": lambda content: True,
        "maintenance_mode_blocks_orders": maintenance_mode_blocks_orders,
        "retry_discord_request": lambda callback, content: callback(content),
        # Reaching this operation while maintenance is active is a test failure.
        "reserve_order_slot": lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("maintenance must return before reserving an order slot")
        ),
    }
    exec(compile(handler, str(source_path), "exec"), namespace)
    return namespace


class MaintenanceAdmissionHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def _assert_maintenance_blocks_order(self, setting):
        namespace = load_on_message_handler()
        message = FakeMessage()
        with patch.dict(os.environ, {"GROX_MAINTENANCE_MODE": setting}):
            await namespace["on_message"](message)

        self.assertEqual(namespace["bot"].processed_commands, 1)
        self.assertEqual(len(message.replies), 1)
        self.assertIn("технічне обслуговування", message.replies[0])

    async def test_owner_prefix_commands_are_processed_before_maintenance_blocks_order(self):
        await self._assert_maintenance_blocks_order("true")

    async def test_malformed_maintenance_setting_fails_closed_in_handler(self):
        await self._assert_maintenance_blocks_order("treu")


if __name__ == "__main__":
    unittest.main()
