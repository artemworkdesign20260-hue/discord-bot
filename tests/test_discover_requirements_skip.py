import ast
import asyncio
from pathlib import Path
import unittest


def load_discover_requirements(compact_result="COMPACTED", bot2=False):
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "discover_requirements"
    )
    module = ast.Module(body=[function], type_ignores=[])

    calls = []

    async def compact_final_requirements(conversation, draft, bot2=False):
        calls.append((conversation, draft, bot2))
        return compact_result

    class FakeThread:
        id = 456

        async def send(self, message):
            return None

    class FakeReply:
        author = type("Author", (), {"id": 123, "bot": False})()
        channel = type("Channel", (), {"id": 456})()
        content = "!skip"

    class FakeBot:
        async def wait_for(self, event, check, timeout):
            return FakeReply()

    class FakeOrder:
        client_id = 123
        thread_id = 456
        task = ""

    async def analyze_requirements(conversation):
        return {"ready": False, "question": "Уточнення?", "final_tz": ""}

    async def save_order(order):
        return None

    async def retry_discord_request(request, *args, **kwargs):
        return await request(*args, **kwargs)

    async def send_chunks(channel, message):
        return await channel.send(message)

    class FakeOrderWriter:
        async def save(self, order):
            return None

    namespace = {
        "Order": type("Order", (), {}),
        "OrderLeaseWriter": type("OrderLeaseWriter", (), {}),
        "discord": type("Discord", (), {"Thread": object, "Message": object}),
        "asyncio": asyncio,
        "CLIENT_TIMEOUT": 10,
        "MAX_REQUIREMENT_ROUNDS": 3,
        "analyze_requirements": analyze_requirements,
        "compact_final_requirements": compact_final_requirements,
        "is_bot2_project": lambda conversation: bot2,
        "requirement_control_action": lambda text: "skip",
        "save_order": save_order,
        "retry_discord_request": retry_discord_request,
        "send_chunks": send_chunks,
        "bot": FakeBot(),
    }
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["discover_requirements"], calls, FakeOrder(), FakeThread(), FakeOrderWriter()


class SkipRequirementsTests(unittest.TestCase):
    def test_skip_compacts_the_full_conversation_before_generation(self):
        discover, calls, order, thread, writer = load_discover_requirements(bot2=False)
        result = asyncio.run(discover(order, thread, "Створи Discord-бота " + "x" * 5500, writer))

        self.assertEqual(result, "COMPACTED")
        self.assertEqual(len(calls), 1)
        conversation, draft, bot2 = calls[0]
        self.assertEqual(conversation, order.task)
        self.assertEqual(draft, conversation)
        self.assertFalse(bot2)

    def test_skip_preserves_bot2_compaction_rules(self):
        discover, calls, order, thread, writer = load_discover_requirements(bot2=True)
        result = asyncio.run(discover(order, thread, "Створи Bot 2 " + "x" * 4000, writer))

        self.assertEqual(result, "COMPACTED")
        self.assertEqual(calls[0][2], True)


if __name__ == "__main__":
    unittest.main()
