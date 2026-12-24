import ast
import asyncio
from pathlib import Path
import unittest
from types import SimpleNamespace

from discord_intake_state import (
    new_intake_state,
    record_client_message,
    prepare_question,
    confirm_question_sent,
    validate_intake_state,
    mark_intake_ready,
    advance_intake_seen_cursor,
)


def load_discover_requirements(
    compact_result="COMPACTED",
    bot2=False,
    first_task="Початкове ТЗ",
    replies=None,
    saved_state=None,
    saved_task=None,
    control_action=None,
    analysis_result=None,
):
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "discover_requirements"
    )
    module = ast.Module(body=[function], type_ignores=[])

    calls = []
    analysis_calls = []

    async def compact_final_requirements(conversation, draft, bot2=False):
        calls.append((conversation, draft, bot2))
        return compact_result

    class FakeThread:
        id = 456
        parent_id = 789

        async def history(self, *, limit, oldest_first):
            if False:
                yield None

        async def send(self, message):
            return None

    class FakeReply:
        id = 104
        author = type("Author", (), {"id": 123, "bot": False})()
        channel = type("Channel", (), {"id": 456})()
        content = "!skip"

    class FakeBot:
        async def wait_for(self, event, check, timeout):
            return FakeReply()

    class FakeOrder:
        order_id = 999
        client_id = 123
        thread_id = 456
        source_channel_id = 789
        task = ""
        intake_state = None
        status = "IN_PROGRESS"

    async def analyze_requirements(conversation):
        analysis_calls.append(conversation)
        return analysis_result or {"ready": False, "question": "Уточнення?", "final_tz": ""}

    async def save_order(order):
        return None

    async def retry_discord_request(request, *args, **kwargs):
        return await request(*args, **kwargs)

    async def send_chunks(channel, message):
        return await channel.send(message)

    class FakeOrderWriter:
        async def save(self, order):
            return None

    order = FakeOrder()
    if saved_state is None:
        state = new_intake_state(100)
        state, _ = record_client_message(
            state, message_id=101, content=first_task, max_length=10000
        )
        state, question_key = prepare_question(state, "Уточнення?")
        state = confirm_question_sent(state, question_key=question_key, message_id=102)
        order.intake_state = state
        order.task = ""
    else:
        order.intake_state = saved_state
        order.task = saved_task or ""
    order.analysis_calls = analysis_calls

    reply_queue = list(replies) if replies is not None else [FakeReply()]
    order.wait_cursors = []

    async def wait_for_next_client_message(*args, **kwargs):
        order.wait_cursors.append(kwargs["after_message_id"])
        if not reply_queue:
            raise AssertionError("unexpected extra client-message wait")
        return SimpleNamespace(
            message=reply_queue.pop(0),
            status="found",
            reason="test",
        )

    namespace = {
        "Order": type("Order", (), {}),
        "OrderLeaseWriter": type("OrderLeaseWriter", (), {}),
        "discord": type("Discord", (), {"Thread": object, "Message": object}),
        "asyncio": asyncio,
        "CLIENT_TIMEOUT": 10,
        "MAX_REQUIREMENT_ROUNDS": 3,
        "MAX_TASK_LENGTH": 10000,
        "validate_intake_state": validate_intake_state,
        "record_client_message": record_client_message,
        "prepare_question": prepare_question,
        "confirm_question_sent": confirm_question_sent,
        "mark_intake_ready": mark_intake_ready,
        "advance_intake_seen_cursor": advance_intake_seen_cursor,
        "wait_for_next_client_message": wait_for_next_client_message,
        "analyze_requirements": analyze_requirements,
        "compact_final_requirements": compact_final_requirements,
        "is_bot2_project": lambda conversation: bot2,
        "requirement_control_action": control_action or (lambda text: "skip"),
        "save_order": save_order,
        "retry_discord_request": retry_discord_request,
        "send_chunks": send_chunks,
        "bot": FakeBot(),
    }
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["discover_requirements"], calls, order, FakeThread(), FakeOrderWriter()


class SkipRequirementsTests(unittest.TestCase):
    def test_awaiting_initial_recovers_first_task_from_exact_thread_cursor(self):
        initial_message = SimpleNamespace(
            id=101,
            author=type("Author", (), {"id": 123, "bot": False})(),
            channel=type("Channel", (), {"id": 456})(),
            content="Початкове ТЗ",
        )
        discover, calls, order, thread, writer = load_discover_requirements(
            saved_state=new_intake_state(100),
            saved_task="",
            replies=[initial_message],
            analysis_result={"ready": True, "question": "", "final_tz": "Фінальне ТЗ"},
        )

        result = asyncio.run(discover(order, thread, "", writer))

        self.assertEqual(result, "COMPACTED")
        self.assertEqual(order.wait_cursors, [100])
        self.assertEqual(order.intake_state["phase"], "READY")
        self.assertEqual(
            order.intake_state["conversation"],
            [{"message_id": 101, "content": "Початкове ТЗ"}],
        )
        self.assertEqual(calls[0][0], "Клієнт: Початкове ТЗ")

    def test_saved_skip_is_reconciled_before_requirements_analysis(self):
        state = new_intake_state(100)
        state, _ = record_client_message(
            state, message_id=101, content="Початкове ТЗ", max_length=10000
        )
        state, question_key = prepare_question(state, "Уточнення?")
        state = confirm_question_sent(
            state, question_key=question_key, message_id=102
        )
        state, result = record_client_message(
            state, message_id=103, content="!skip", max_length=10000
        )
        self.assertEqual(result, "accepted")
        transcript = (
            "Клієнт: Початкове ТЗ"
            "\n\nGrox: Уточнення?"
            "\n\nКлієнт: !skip"
        )
        discover, calls, order, thread, writer = load_discover_requirements(
            saved_state=state,
            saved_task=transcript,
            control_action=lambda text: "skip" if text == "!skip" else None,
        )

        result = asyncio.run(discover(order, thread, "Початкове ТЗ", writer))

        self.assertEqual(result, "COMPACTED")
        self.assertEqual(order.intake_state["phase"], "READY")
        self.assertEqual(order.analysis_calls, [])
        self.assertEqual(order.wait_cursors, [])
        self.assertEqual(calls[0][0], "Клієнт: Початкове ТЗ\n\nGrox: Уточнення?")

    def test_saved_cancel_is_reconciled_before_requirements_analysis(self):
        state = new_intake_state(100)
        state, _ = record_client_message(
            state, message_id=101, content="Початкове ТЗ", max_length=10000
        )
        state, question_key = prepare_question(state, "Уточнення?")
        state = confirm_question_sent(
            state, question_key=question_key, message_id=102
        )
        state, _ = record_client_message(
            state, message_id=103, content="!cancel", max_length=10000
        )
        transcript = (
            "Клієнт: Початкове ТЗ"
            "\n\nGrox: Уточнення?"
            "\n\nКлієнт: !cancel"
        )
        discover, calls, order, thread, writer = load_discover_requirements(
            saved_state=state,
            saved_task=transcript,
            control_action=lambda text: "cancel" if text == "!cancel" else None,
        )

        result = asyncio.run(discover(order, thread, "Початкове ТЗ", writer))

        self.assertIsNone(result)
        self.assertEqual(order.status, "CANCELLED")
        self.assertEqual(order.analysis_calls, [])
        self.assertEqual(order.wait_cursors, [])
        self.assertNotIn("!cancel", order.task)

    def test_saved_unknown_command_recovery_is_idempotent_after_filter_save(self):
        state = new_intake_state(100)
        state, _ = record_client_message(
            state, message_id=101, content="Початкове ТЗ", max_length=10000
        )
        state, question_key = prepare_question(state, "Уточнення?")
        state = confirm_question_sent(
            state, question_key=question_key, message_id=102
        )
        state, _ = record_client_message(
            state, message_id=103, content="!unknown", max_length=10000
        )
        # Simulate a crash after the filtered transcript was persisted but
        # before the acknowledgement was sent.
        filtered_transcript = (
            "Клієнт: Початкове ТЗ"
            "\n\nGrox: Уточнення?"
        )
        discover, calls, order, thread, writer = load_discover_requirements(
            saved_state=state,
            saved_task=filtered_transcript,
            control_action=lambda text: "unknown" if text.startswith("!") else None,
            analysis_result={"ready": True, "question": "", "final_tz": "Фінальне ТЗ"},
        )

        result = asyncio.run(discover(order, thread, "Початкове ТЗ", writer))

        self.assertEqual(result, "COMPACTED")
        self.assertEqual(order.analysis_calls, [filtered_transcript])
        self.assertNotIn("!unknown", order.task)
        self.assertEqual(order.intake_state["phase"], "READY")


    def test_saved_unknown_command_recovery_handles_literal_backslash_newlines(self):
        state = new_intake_state(100)
        state, _ = record_client_message(
            state, message_id=101, content="Початкове ТЗ", max_length=10000
        )
        state, question_key = prepare_question(state, "Уточнення?")
        state = confirm_question_sent(state, question_key=question_key, message_id=102)
        state, _ = record_client_message(
            state, message_id=103, content="!unknown", max_length=10000
        )
        # Production's persisted conversation format uses literal \\n tokens.
        transcript = (
            "Клієнт: Початкове ТЗ"
            "\\n\\nGrox: Уточнення?"
            "\\n\\nКлієнт: !unknown"
        )
        filtered = (
            "Клієнт: Початкове ТЗ"
            "\\n\\nGrox: Уточнення?"
        )
        discover, calls, order, thread, writer = load_discover_requirements(
            saved_state=state,
            saved_task=transcript,
            control_action=lambda text: "unknown" if text.startswith("!") else None,
            analysis_result={"ready": True, "question": "", "final_tz": "Фінальне ТЗ"},
        )

        result = asyncio.run(discover(order, thread, "Початкове ТЗ", writer))

        self.assertEqual(result, "COMPACTED")
        self.assertEqual(order.analysis_calls, [filtered])
        self.assertNotIn("!unknown", order.task)
        self.assertEqual(order.intake_state["phase"], "READY")

    def test_unknown_control_command_is_removed_before_model_analysis(self):
        reply = SimpleNamespace(
            id=103,
            author=type("Author", (), {"id": 123, "bot": False})(),
            channel=type("Channel", (), {"id": 456})(),
            content="!unknown",
        )
        discover, calls, order, thread, writer = load_discover_requirements(
            replies=[reply],
            control_action=lambda text: "unknown" if text.startswith("!") else None,
            analysis_result={"ready": True, "question": "", "final_tz": "Фінальне ТЗ"},
        )

        result = asyncio.run(discover(order, thread, "Початкове ТЗ", writer))

        self.assertEqual(result, "COMPACTED")
        self.assertEqual(len(order.analysis_calls), 1)
        self.assertNotIn("!unknown", order.analysis_calls[0])
        self.assertNotIn("!unknown", order.task)
        self.assertEqual(order.intake_state["phase"], "READY")

    def test_skip_compacts_the_full_conversation_before_generation(self):
        discover, calls, order, thread, writer = load_discover_requirements(bot2=False, first_task="Створи Discord-бота " + "x" * 5500)
        result = asyncio.run(discover(order, thread, "Створи Discord-бота " + "x" * 5500, writer))

        self.assertEqual(result, "COMPACTED")
        self.assertEqual(len(calls), 1)
        conversation, draft, bot2 = calls[0]
        self.assertEqual(conversation, order.task)
        self.assertEqual(draft, conversation)
        self.assertFalse(bot2)

    def test_invalid_reply_is_skipped_and_next_valid_reply_is_accepted(self):
        author = type("Author", (), {"id": 123, "bot": False})()
        channel = type("Channel", (), {"id": 456})()
        replies = [
            SimpleNamespace(id=104, author=author, channel=channel, content="   "),
            SimpleNamespace(id=105, author=author, channel=channel, content="!skip"),
        ]
        discover, calls, order, thread, writer = load_discover_requirements(
            replies=replies,
        )

        result = asyncio.run(
            discover(order, thread, "Початкове ТЗ", writer)
        )

        self.assertEqual(result, "COMPACTED")
        self.assertEqual(order.wait_cursors, [102, 104])
        self.assertEqual(order.intake_state["phase"], "READY")
        self.assertEqual(order.intake_state["last_message_id"], 105)
        self.assertEqual(order.intake_state["last_seen_message_id"], 105)
        self.assertEqual(len(calls), 1)

    def test_skip_preserves_bot2_compaction_rules(self):
        discover, calls, order, thread, writer = load_discover_requirements(bot2=True, first_task="Створи Bot 2 " + "x" * 4000)
        result = asyncio.run(discover(order, thread, "Створи Bot 2 " + "x" * 4000, writer))

        self.assertEqual(result, "COMPACTED")
        self.assertEqual(calls[0][2], True)


if __name__ == "__main__":
    unittest.main()
