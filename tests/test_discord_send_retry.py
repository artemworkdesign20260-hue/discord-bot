import ast
import asyncio
import math
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
import unittest


class FakeHTTPException(Exception):
    def __init__(self, status, message="rate limit", retry_after="0"):
        super().__init__(message)
        self.status = status
        self.response = SimpleNamespace(headers={"Retry-After": retry_after})


def load_retry_function():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "retry_discord_request"
    )
    module = ast.Module(body=[function], type_ignores=[])
    async def sleep_in_chunks(delay):
        return None

    namespace = {
        "asyncio": asyncio,
        "discord": SimpleNamespace(HTTPException=FakeHTTPException),
        "discord_retry_delay": lambda error, attempt: (0, "test retry"),
        "sleep_in_chunks": sleep_in_chunks,
    }
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["retry_discord_request"]


def load_retry_function_with_real_delay():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    nodes = []
    for node in tree.body:
        if (
            isinstance(node, ast.ClassDef)
            and node.name == "DiscordRetryAfterUnrepresentable"
        ) or (
            isinstance(node, ast.FunctionDef)
            and node.name == "discord_retry_delay"
        ) or (
            isinstance(node, ast.AsyncFunctionDef)
            and node.name == "retry_discord_request"
        ):
            nodes.append(node)
    module = ast.Module(body=nodes, type_ignores=[])

    async def sleep_in_chunks(delay):
        return None

    namespace = {
        "asyncio": asyncio,
        "math": math,
        "Decimal": Decimal,
        "InvalidOperation": __import__("decimal").InvalidOperation,
        "discord": SimpleNamespace(HTTPException=FakeHTTPException),
        "sleep_in_chunks": sleep_in_chunks,
    }
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["retry_discord_request"], namespace["DiscordRetryAfterUnrepresentable"]


def load_resume_intake_discord_retry_fallback():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "resume_interrupted_intake"
    )
    outer_try = next(node for node in function.body if isinstance(node, ast.Try))
    handler = next(
        node for node in outer_try.handlers
        if isinstance(node.type, ast.Name) and node.type.id == "Exception"
    )
    has_interrupt = any(
        isinstance(node, ast.Constant)
        and node.value == "INTERRUPTED"
        for node in ast.walk(handler)
    )
    has_save = any(
        isinstance(node, ast.Attribute)
        and node.attr == "save"
        for node in ast.walk(handler)
    )
    return has_interrupt, has_save




def load_resume_intake_rejected_no_effect_handler():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "resume_interrupted_intake"
    )
    outer_try = next(node for node in function.body if isinstance(node, ast.Try))
    handler_types = [
        node.type.id if isinstance(node.type, ast.Name) else None
        for node in outer_try.handlers
    ]
    handler = next(
        node for node in outer_try.handlers
        if isinstance(node.type, ast.Name)
        and node.type.id == "ProviderOperationRejectedNoEffect"
    )
    has_error_status = any(
        isinstance(node, ast.Constant) and node.value == "ERROR"
        for node in ast.walk(handler)
    )
    has_save = any(
        isinstance(node, ast.Attribute) and node.attr == "save"
        for node in ast.walk(handler)
    )
    has_error_stage = any(
        isinstance(node, ast.Attribute) and node.attr == "error_stage"
        for node in ast.walk(handler)
    )
    has_stage_fallback = any(
        isinstance(node, ast.Name) and node.id == "current_stage"
        for node in ast.walk(handler)
    )
    return (
        handler_types,
        has_error_status,
        has_save,
        has_error_stage,
        has_stage_fallback,
    )


def load_process_order_deployment_error_stage_preservation():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "process_order"
    )
    for node in ast.walk(function):
        if not isinstance(node, ast.ExceptHandler):
            continue
        if not isinstance(node.type, ast.Name) or node.type.id != "Exception":
            continue
        has_safe_error = any(
            isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id == "safe_error_detail"
            for child in ast.walk(node)
        )
        has_software_bot_marker = any(
            isinstance(child, ast.Constant)
            and child.value == "[SOFTWARE BOT PROCESS ERROR]"
            for child in ast.walk(node)
        )
        if not has_safe_error or not has_software_bot_marker:
            continue
        for child in ast.walk(node):
            if (
                isinstance(child, ast.Assign)
                and any(
                    isinstance(target, ast.Attribute)
                    and target.attr == "error_stage"
                    for target in child.targets
                )
                and isinstance(child.value, ast.BoolOp)
                and isinstance(child.value.op, ast.Or)
                and isinstance(child.value.values[0], ast.Attribute)
                and child.value.values[0].attr == "error_stage"
            ):
                return True
    return False


def load_process_order_completion_notice_stage():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "process_order"
    )
    stage_lines = [
        node.lineno
        for node in ast.walk(function)
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "current_stage"
            for target in node.targets
        )
        and isinstance(node.value, ast.Constant)
        and node.value.value == "discord_completion_notice"
    ]
    send_lines = [
        node.lineno
        for node in ast.walk(function)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "send_order_completion_notice"
    ]
    if not stage_lines or not send_lines:
        return False
    return min(stage_lines) < min(send_lines)


def load_process_order_discord_retry_handler():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "process_order"
    )
    outer_try = next(node for node in function.body if isinstance(node, ast.Try))
    handler = next(
        node for node in outer_try.handlers
        if isinstance(node.type, ast.Name)
        and node.type.id == "DiscordRetryAfterUnrepresentable"
    )
    handler_types = [
        node.type.id if isinstance(node.type, ast.Name) else None
        for node in outer_try.handlers
    ]
    calls = [
        node.func.id
        for node in ast.walk(handler)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    ]
    return handler_types, calls


def load_resume_deployment_exception_types():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "resume_interrupted_deployment"
    )
    try_node = next(node for node in function.body if isinstance(node, ast.Try))
    result = []
    for handler in try_node.handlers:
        if isinstance(handler.type, ast.Name):
            result.append(handler.type.id)
        elif isinstance(handler.type, ast.Tuple):
            result.append(tuple(
                item.id for item in handler.type.elts if isinstance(item, ast.Name)
            ))
        else:
            result.append(None)
    return result


def load_discord_retry_recovery_helper():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "mark_order_interrupted_for_discord_retry"
    )
    module = ast.Module(body=[function], type_ignores=[])
    namespace = {}
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["mark_order_interrupted_for_discord_retry"]


def load_thread_retry_function():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "create_order_thread_with_retry"
    )
    module = ast.Module(body=[function], type_ignores=[])

    class RetryAfterUnrepresentable(RuntimeError):
        pass

    async def sleep_in_chunks(delay):
        return None

    def reject_unrepresentable(error, attempt):
        raise ValueError("refusing an early retry")

    namespace = {
        "discord": SimpleNamespace(
            HTTPException=FakeHTTPException,
            Message=object,
        ),
        "Order": object,
        "discord_retry_delay": reject_unrepresentable,
        "sleep_in_chunks": sleep_in_chunks,
        "DiscordThreadRateLimitRetryUnrepresentable": RetryAfterUnrepresentable,
    }
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["create_order_thread_with_retry"], RetryAfterUnrepresentable


def load_retry_delay_function():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "discord_retry_delay"
    )
    module = ast.Module(body=[function], type_ignores=[])
    namespace = {"math": __import__("math"), "Decimal": Decimal, "InvalidOperation": __import__("decimal").InvalidOperation}
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["discord_retry_delay"]


def load_progress_notification_function():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "notify_order_progress"
    )
    module = ast.Module(body=[function], type_ignores=[])
    async def retry(request, *args, **kwargs):
        return await request(*args, **kwargs)
    namespace = {"asyncio": asyncio, "retry_discord_request": retry}
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["notify_order_progress"]


class DiscordSendRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_progress_notification_failure_does_not_abort_workflow(self):
        notify = load_progress_notification_function()

        class BrokenChannel:
            async def send(self, message):
                raise RuntimeError("Discord unavailable")

        await notify(BrokenChannel(), "progress")


    async def test_progress_notification_preserves_cancellation(self):
        notify = load_progress_notification_function()

        class CancelledChannel:
            async def send(self, message):
                raise asyncio.CancelledError()

        with self.assertRaises(asyncio.CancelledError):
            await notify(CancelledChannel(), "progress")


    def test_retry_after_rejects_non_finite_values(self):
        delay = load_retry_delay_function()
        for value in ("inf", "-inf", "nan", "Infinity", "not-a-number"):
            with self.subTest(retry_after=value):
                seconds, _ = delay(FakeHTTPException(429, retry_after=value), 1)
                self.assertEqual(seconds, 60)

    def test_retry_after_preserves_large_finite_values_exactly(self):
        delay = load_retry_delay_function()
        for value in ("5000.25", "9007199254740993", "999999999999999999999", "1e309"):
            with self.subTest(retry_after=value):
                seconds, _ = delay(FakeHTTPException(429, retry_after=value), 1)
                self.assertEqual(seconds, math.ceil(Decimal(value)))

    def test_pathological_retry_after_fails_closed_instead_of_retrying_early(self):
        delay = load_retry_delay_function()
        with self.assertRaisesRegex(ValueError, "refusing an early retry"):
            delay(FakeHTTPException(429, retry_after="1e1001"), 1)

    def test_cloudflare_retry_after_is_never_shortened(self):
        delay = load_retry_delay_function()
        seconds, _ = delay(
            FakeHTTPException(403, "Cloudflare 1015 rate limited", retry_after="7200"),
            1,
        )
        self.assertEqual(seconds, 7200)

    def test_retry_after_rounds_fractional_seconds_up(self):
        delay = load_retry_delay_function()
        seconds, _ = delay(FakeHTTPException(429, retry_after="61.2"), 1)
        self.assertEqual(seconds, 62)

    def test_retry_after_negative_value_uses_backoff(self):
        delay = load_retry_delay_function()
        for value in ("-5", "-1e1001", "-1e100000000"):
            with self.subTest(retry_after=value):
                seconds, _ = delay(FakeHTTPException(429, retry_after=value), 1)
                self.assertEqual(seconds, 60)

    async def test_thread_retry_after_parse_failure_is_marked_definitive_no_effect(self):
        retry, expected_error = load_thread_retry_function()

        class Message:
            async def create_thread(self, **kwargs):
                raise FakeHTTPException(429)

        with self.assertRaises(expected_error) as raised:
            await retry(Message(), SimpleNamespace(order_id=3001))

        self.assertIsInstance(raised.exception.__cause__, ValueError)


    async def test_unrepresentable_retry_after_raises_recoverable_error_without_retry(self):
        retry, expected_error = load_retry_function_with_real_delay()
        calls = 0

        async def send():
            nonlocal calls
            calls += 1
            raise FakeHTTPException(429, retry_after="1e1001")

        with self.assertRaises(expected_error) as raised:
            await retry(send)
        self.assertIsInstance(raised.exception.__cause__, ValueError)
        self.assertEqual(calls, 1)

    def test_discord_retry_interruption_preserves_initial_intake_resume_gate(self):
        from discord_intake_state import is_intake_resume_candidate, new_intake_state

        mark_interrupted = load_discord_retry_recovery_helper()
        order = SimpleNamespace(
            status="IN_PROGRESS",
            error_type=None,
            error_stage=None,
        )
        self.assertTrue(
            mark_interrupted(order, RuntimeError("rate limit"), "initial_intake")
        )
        payload = {
            "intake_state": new_intake_state(100000000000000001),
            "task": "",
            "project_type": None,
        }
        self.assertEqual(order.status, "INTERRUPTED")
        self.assertTrue(is_intake_resume_candidate(order.status, payload))
        self.assertEqual(order.error_stage, "initial_intake")

    def test_discord_retry_interruption_preserves_ready_deployment_resume_gate(self):
        from discord_intake_state import (
            is_ready_deployment_handoff,
            mark_intake_ready,
            new_intake_state,
            record_client_message,
        )

        mark_interrupted = load_discord_retry_recovery_helper()
        source_id = 100000000000000001
        first_id = 100000000000000010
        final_task = "Build a Discord bot with help and status commands"
        intake, _ = record_client_message(
            new_intake_state(source_id),
            message_id=first_id,
            content="Build a Discord bot",
            max_length=100,
        )
        ready = mark_intake_ready(intake, final_task=final_task)
        order = SimpleNamespace(
            status="IN_PROGRESS",
            error_type=None,
            error_stage=None,
        )
        self.assertTrue(
            mark_interrupted(order, RuntimeError("rate limit"), "software_bot_build_and_deploy")
        )
        payload = {
            "intake_state": ready,
            "task": final_task,
            "project_type": "IT-проєкт",
        }
        self.assertEqual(order.status, "INTERRUPTED")
        self.assertTrue(is_ready_deployment_handoff(order.status, payload))

    def test_resume_intake_catches_discord_retry_and_persists_interruption(self):
        has_interrupt, has_save = load_resume_intake_discord_retry_fallback()
        self.assertTrue(has_interrupt)
        self.assertTrue(has_save)

    def test_resume_intake_terminalizes_definitive_provider_rejection(self):
        (
            handler_types,
            has_error_status,
            has_save,
            has_error_stage,
            has_stage_fallback,
        ) = load_resume_intake_rejected_no_effect_handler()
        self.assertIn("ProviderOperationRejectedNoEffect", handler_types)
        self.assertLess(
            handler_types.index("ProviderOperationRejectedNoEffect"),
            handler_types.index("Exception"),
        )
        self.assertTrue(has_error_status)
        self.assertTrue(has_save)
        self.assertTrue(has_error_stage)
        self.assertTrue(has_stage_fallback)

    def test_process_order_preserves_specific_deployment_error_stage(self):
        self.assertTrue(load_process_order_deployment_error_stage_preservation())

    def test_process_order_records_completion_notice_stage_before_send(self):
        self.assertTrue(load_process_order_completion_notice_stage())

    def test_process_order_handles_discord_retry_without_fallback_send(self):
        handler_types, calls = load_process_order_discord_retry_handler()
        self.assertIn("DiscordRetryAfterUnrepresentable", handler_types)
        self.assertLess(
            handler_types.index("DiscordRetryAfterUnrepresentable"),
            handler_types.index("Exception"),
        )
        self.assertIn("mark_order_interrupted_for_discord_retry", calls)
        self.assertNotIn("retry_discord_request", calls)

    def test_resume_deployment_catches_discord_retry_before_generic_error(self):
        handler_types = load_resume_deployment_exception_types()
        self.assertIn("DiscordRetryAfterUnrepresentable", handler_types)
        self.assertLess(
            handler_types.index("DiscordRetryAfterUnrepresentable"),
            handler_types.index("Exception"),
        )

    def test_discord_retry_during_failed_thread_notice_does_not_create_unresumable_interruption(self):
        mark_interrupted = load_discord_retry_recovery_helper()
        order = SimpleNamespace(
            status="WAITING_TZ",
            thread_id=0,
            error_type=None,
            error_stage=None,
        )
        self.assertFalse(
            mark_interrupted(order, RuntimeError("rate limit"), "create_thread")
        )
        self.assertEqual(order.status, "ERROR")
        self.assertEqual(order.error_type, "RuntimeError")
        self.assertEqual(order.error_stage, "create_thread")

    def test_discord_retry_interruption_does_not_downgrade_completed_order(self):
        mark_interrupted = load_discord_retry_recovery_helper()
        order = SimpleNamespace(
            status="COMPLETED",
            error_type=None,
            error_stage=None,
        )
        self.assertFalse(
            mark_interrupted(order, RuntimeError("rate limit"), "post_delivery_chat")
        )
        self.assertEqual(order.status, "COMPLETED")

    async def test_retries_global_429_and_sends_once(self):
        retry = load_retry_function()
        calls = 0

        async def send():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise FakeHTTPException(429)
            return "sent"

        self.assertEqual(await retry(send), "sent")
        self.assertEqual(calls, 2)

    async def test_retries_cloudflare_1015(self):
        retry = load_retry_function()
        calls = 0

        async def send():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise FakeHTTPException(403, "Cloudflare 1015 rate limited")
            return "sent"

        self.assertEqual(await retry(send), "sent")
        self.assertEqual(calls, 2)

    async def test_does_not_retry_permission_errors(self):
        retry = load_retry_function()
        calls = 0

        async def send():
            nonlocal calls
            calls += 1
            raise FakeHTTPException(403, "Forbidden")

        with self.assertRaises(FakeHTTPException):
            await retry(send)
        self.assertEqual(calls, 1)

    async def test_stops_after_bounded_attempts(self):
        retry = load_retry_function()
        calls = 0

        async def send():
            nonlocal calls
            calls += 1
            raise FakeHTTPException(429)

        with self.assertRaises(FakeHTTPException):
            await retry(send)
        self.assertEqual(calls, 4)


    async def test_does_not_retry_generic_server_error(self):
        retry = load_retry_function()
        calls = 0

        async def send():
            nonlocal calls
            calls += 1
            raise FakeHTTPException(500, "server error")

        with self.assertRaises(FakeHTTPException):
            await retry(send)
        self.assertEqual(calls, 1)

    async def test_does_not_retry_transport_timeout(self):
        retry = load_retry_function()
        calls = 0

        async def send():
            nonlocal calls
            calls += 1
            raise TimeoutError("response lost after request submission")

        with self.assertRaises(TimeoutError):
            await retry(send)
        self.assertEqual(calls, 1)

    async def test_does_not_retry_cancelled_send(self):
        retry = load_retry_function()
        calls = 0

        async def send():
            nonlocal calls
            calls += 1
            raise asyncio.CancelledError()

        with self.assertRaises(asyncio.CancelledError):
            await retry(send)
        self.assertEqual(calls, 1)


    async def test_preserves_same_nonce_across_rate_limit_retry(self):
        retry = load_retry_function()
        calls = []
        stable_nonce = 123456

        async def send(**kwargs):
            calls.append(kwargs.get("nonce"))
            if len(calls) == 1:
                raise FakeHTTPException(429)
            return "sent"

        self.assertEqual(await retry(send, nonce=stable_nonce), "sent")
        self.assertEqual(calls, [stable_nonce, stable_nonce])


    def test_resume_intake_initializes_error_stage_before_try(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "resume_interrupted_intake"
        )
        try_index = next(
            index for index, node in enumerate(function.body)
            if isinstance(node, ast.Try)
        )
        stage_initializations = [
            index
            for index, node in enumerate(function.body)
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "current_stage"
                for target in node.targets
            )
            and isinstance(node.value, ast.Constant)
            and node.value.value == "intake_recovery"
        ]
        self.assertTrue(stage_initializations)
        self.assertLess(stage_initializations[0], try_index)


if __name__ == "__main__":
    unittest.main()
