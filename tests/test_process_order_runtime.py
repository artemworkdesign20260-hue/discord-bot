"""Behavioral tests for process_order lease and admission boundaries."""

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
import unittest


SOURCE = Path(__file__).resolve().parents[1] / "main.py"


class OrderLeaseOwnershipLost(Exception):
    pass


class OrderLeaseFinalizationUncertain(RuntimeError):
    pass


class OrderLeaseFinalizationPreparationFailed(RuntimeError):
    pass


def load_process_order(namespace):
    namespace.setdefault("OrderLeaseFinalizationUncertain", OrderLeaseFinalizationUncertain)
    namespace.setdefault("OrderLeaseFinalizationPreparationFailed", OrderLeaseFinalizationPreparationFailed)
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "process_order"
    )
    module = ast.fix_missing_locations(
        ast.Module(body=[function], type_ignores=[])
    )
    exec(compile(module, str(SOURCE), "exec"), namespace)
    return namespace["process_order"]


class ProcessOrderRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def make_message(self, *, author_id=123):
        return SimpleNamespace(
            id=789,
            author=SimpleNamespace(id=author_id, mention="<@123>"),
            channel=SimpleNamespace(),
        )

    async def test_non_owner_is_rejected_before_reserving_or_creating(self):
        active_orders = set()
        calls = []

        async def create_order(_message):
            calls.append("create_order")
            raise AssertionError("non-owner must not create an order")

        namespace = {
            "asyncio": asyncio,
            "discord": SimpleNamespace(Message=object),
            "GROX_OWNER_ID": 123,
            "active_orders": active_orders,
            "active_clients": {},
            "create_order": create_order,
            "release_order_slot": lambda *args: calls.append("release"),
        }
        process_order = load_process_order(namespace)

        await process_order(self.make_message(author_id=456))

        self.assertEqual(calls, [])
        self.assertEqual(active_orders, set())

    async def test_missing_order_releases_reserved_slot(self):
        message = self.make_message()
        active_orders = set()
        active_clients = {123: 1}
        releases = []

        async def create_order(_message):
            return None

        def release_order_slot(message_id, client_id, orders, clients):
            releases.append((message_id, client_id))
            orders.discard(message_id)
            clients[client_id] -= 1

        namespace = {
            "asyncio": asyncio,
            "discord": SimpleNamespace(Message=object),
            "GROX_OWNER_ID": 123,
            "active_orders": active_orders,
            "active_clients": active_clients,
            "create_order": create_order,
            "release_order_slot": release_order_slot,
        }
        process_order = load_process_order(namespace)

        await process_order(message)

        self.assertEqual(releases, [(message.id, message.author.id)])
        self.assertEqual(active_orders, set())
        self.assertEqual(active_clients[123], 0)

    async def test_lease_loss_during_intake_snapshot_skips_final_write_and_notice(self):
        message = self.make_message()
        active_orders = set()
        active_clients = {123: 1}
        releases = []
        sends = []
        lease_events = []
        order = SimpleNamespace(order_id=42, intake_state=None)

        class FakeLeaseContext:
            lost = False

            def start_heartbeat(self, worker_task):
                lease_events.append(("start", worker_task is asyncio.current_task()))

            async def stop_heartbeat(self):
                lease_events.append(("stop",))

        lease_context = FakeLeaseContext()

        class FakeOrderWriter:
            def __init__(self, _lease):
                self.save_calls = 0

            async def save(self, _order):
                self.save_calls += 1
                if self.save_calls == 2:
                    raise OrderLeaseOwnershipLost("fence rejected stale worker")

        writer_holder = {}

        def make_writer(lease):
            writer = FakeOrderWriter(lease)
            writer_holder["writer"] = writer
            return writer

        async def create_order(_message):
            return order, lease_context

        def new_intake_state(message_id):
            return {"phase": "AWAITING_INITIAL", "last_message_id": message_id}

        def release_order_slot(message_id, client_id, orders, clients):
            releases.append((message_id, client_id))
            orders.discard(message_id)
            clients[client_id] -= 1

        async def forbidden_notice(*args, **kwargs):
            sends.append((args, kwargs))
            raise AssertionError("stale worker must not notify Discord")

        namespace = {
            "asyncio": asyncio,
            "discord": SimpleNamespace(Message=object),
            "GROX_OWNER_ID": 123,
            "active_orders": active_orders,
            "active_clients": active_clients,
            "create_order": create_order,
            "OrderLeaseWriter": make_writer,
            "OrderLeaseOwnershipLost": OrderLeaseOwnershipLost,
            "new_intake_state": new_intake_state,
            "release_order_slot": release_order_slot,
            "retry_discord_request": forbidden_notice,
        }
        process_order = load_process_order(namespace)

        await process_order(message)

        self.assertEqual(writer_holder["writer"].save_calls, 2)
        self.assertEqual(order.intake_state["last_message_id"], message.id)
        self.assertEqual(lease_events[0][0], "start")
        self.assertEqual(lease_events.count(("stop",)), 1)
        self.assertEqual(releases, [(message.id, message.author.id)])
        self.assertEqual(active_orders, set())
        self.assertEqual(active_clients[123], 0)
        self.assertEqual(sends, [])


    async def test_cancellation_after_intake_snapshot_persists_interrupted_and_releases(self):
        message = self.make_message()
        active_orders = set()
        active_clients = {123: 1}
        releases = []
        order = SimpleNamespace(
            order_id=43,
            intake_state=None,
            status="WAITING_TZ",
            error_type=None,
            error_stage=None,
        )
        lease_events = []
        saved_statuses = []

        class FakeLeaseContext:
            lost = False

            def start_heartbeat(self, worker_task):
                lease_events.append(("start", worker_task is asyncio.current_task()))

            async def stop_heartbeat(self):
                lease_events.append(("stop",))

        class FakeOrderWriter:
            def __init__(self, _lease):
                self.save_calls = 0

            async def save(self, saved_order):
                self.save_calls += 1
                saved_statuses.append(saved_order.status)
                if self.save_calls == 2:
                    asyncio.current_task().cancel()
                    await asyncio.sleep(0)

        def release_order_slot(message_id, client_id, orders, clients):
            releases.append((message_id, client_id))
            orders.discard(message_id)
            clients[client_id] -= 1

        namespace = {
            "asyncio": asyncio,
            "discord": SimpleNamespace(Message=object),
            "GROX_OWNER_ID": 123,
            "active_orders": active_orders,
            "active_clients": active_clients,
            "create_order": lambda _message: asyncio.sleep(0, result=(order, FakeLeaseContext())),
            "OrderLeaseWriter": FakeOrderWriter,
            "new_intake_state": lambda message_id: {
                "phase": "AWAITING_INITIAL",
                "last_message_id": message_id,
            },
            "release_order_slot": release_order_slot,
        }
        process_order = load_process_order(namespace)

        task = asyncio.create_task(process_order(message))
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertEqual(order.intake_state["last_message_id"], message.id)
        self.assertEqual(order.status, "INTERRUPTED")
        self.assertEqual(saved_statuses[-1], "INTERRUPTED")
        self.assertEqual(saved_statuses.count("INTERRUPTED"), 1)
        self.assertEqual(lease_events.count(("stop",)), 1)
        self.assertEqual(releases, [(message.id, message.author.id)])
        self.assertEqual(active_orders, set())
        self.assertEqual(active_clients[123], 0)

    async def test_unknown_thread_creation_outcome_is_interrupted_without_retry(self):
        message = self.make_message()
        active_orders = set()
        active_clients = {123: 1}
        releases = []
        sends = []
        order = SimpleNamespace(
            order_id=44,
            intake_state=None,
            status="WAITING_TZ",
            error_type=None,
            error_stage=None,
        )
        lease_events = []
        saved_statuses = []

        class ProviderOperationOutcomeUnknown(Exception):
            pass

        class FakeLeaseContext:
            lost = False

            def start_heartbeat(self, worker_task):
                lease_events.append(("start", worker_task is asyncio.current_task()))

            async def stop_heartbeat(self):
                lease_events.append(("stop",))

        class FakeOrderWriter:
            terminal_status = None

            def __init__(self, _lease):
                self.save_calls = 0

            async def save(self, saved_order):
                self.save_calls += 1
                saved_statuses.append(saved_order.status)

        lease_context = FakeLeaseContext()

        async def create_order(_message):
            return order, lease_context

        async def unknown_thread_result(*args, **kwargs):
            raise ProviderOperationOutcomeUnknown("Discord create response was lost")

        async def forbidden_send(*args, **kwargs):
            sends.append((args, kwargs))
            raise AssertionError("ambiguous create must not trigger a retry notice")

        def release_order_slot(message_id, client_id, orders, clients):
            releases.append((message_id, client_id))
            orders.discard(message_id)
            clients[client_id] -= 1

        namespace = {
            "asyncio": asyncio,
            "discord": SimpleNamespace(Message=object),
            "GROX_OWNER_ID": 123,
            "active_orders": active_orders,
            "active_clients": active_clients,
            "create_order": create_order,
            "OrderLeaseWriter": FakeOrderWriter,
            "new_intake_state": lambda message_id: {
                "phase": "AWAITING_INITIAL",
                "last_message_id": message_id,
            },
            "create_or_recover_order_thread": unknown_thread_result,
            "ProviderOperationOutcomeUnknown": ProviderOperationOutcomeUnknown,
            "ProviderOperationRecoveryRequired": type("ProviderOperationRecoveryRequired", (Exception,), {}),
            "ProviderOperationRejectedNoEffect": type("ProviderOperationRejectedNoEffect", (Exception,), {}),
            "bot": SimpleNamespace(),
            "create_order_thread_with_retry": forbidden_send,
            "retry_discord_request": forbidden_send,
            "release_order_slot": release_order_slot,
        }
        process_order = load_process_order(namespace)

        await process_order(message)

        self.assertEqual(order.status, "INTERRUPTED")
        self.assertEqual(order.error_type, "ProviderOperationOutcomeUnknown")
        self.assertEqual(order.error_stage, "create_thread")
        self.assertGreaterEqual(saved_statuses.count("INTERRUPTED"), 1)
        self.assertEqual(sends, [])
        self.assertEqual(lease_events.count(("stop",)), 1)
        self.assertEqual(releases, [(message.id, message.author.id)])
        self.assertEqual(active_orders, set())
        self.assertEqual(active_clients[123], 0)


    async def test_definitive_thread_rejection_is_terminal_without_retry(self):
        message = self.make_message()
        active_orders = set()
        active_clients = {123: 1}
        releases = []
        sends = []
        order = SimpleNamespace(
            order_id=45,
            intake_state=None,
            status="WAITING_TZ",
            error_type=None,
            error_stage=None,
        )
        saved_statuses = []
        lease_events = []

        class ProviderOperationRejectedNoEffect(Exception):
            pass

        class FakeLeaseContext:
            lost = False

            def start_heartbeat(self, worker_task):
                lease_events.append(("start", worker_task is asyncio.current_task()))

            async def stop_heartbeat(self):
                lease_events.append(("stop",))

        class FakeOrderWriter:
            terminal_status = None

            def __init__(self, _lease):
                self.save_calls = 0

            async def save(self, saved_order):
                self.save_calls += 1
                saved_statuses.append(saved_order.status)

        async def create_order(_message):
            return order, FakeLeaseContext()

        async def rejected_thread_result(*args, **kwargs):
            raise ProviderOperationRejectedNoEffect("Discord rejected thread creation")

        async def forbidden_send(*args, **kwargs):
            sends.append((args, kwargs))
            raise AssertionError("definitive rejection must not be retried")

        def release_order_slot(message_id, client_id, orders, clients):
            releases.append((message_id, client_id))
            orders.discard(message_id)
            clients[client_id] -= 1

        namespace = {
            "asyncio": asyncio,
            "discord": SimpleNamespace(Message=object),
            "GROX_OWNER_ID": 123,
            "active_orders": active_orders,
            "active_clients": active_clients,
            "create_order": create_order,
            "OrderLeaseWriter": FakeOrderWriter,
            "new_intake_state": lambda message_id: {
                "phase": "AWAITING_INITIAL",
                "last_message_id": message_id,
            },
            "create_or_recover_order_thread": rejected_thread_result,
            "ProviderOperationOutcomeUnknown": type("ProviderOperationOutcomeUnknown", (Exception,), {}),
            "ProviderOperationRecoveryRequired": type("ProviderOperationRecoveryRequired", (Exception,), {}),
            "ProviderOperationRejectedNoEffect": ProviderOperationRejectedNoEffect,
            "bot": SimpleNamespace(),
            "create_order_thread_with_retry": forbidden_send,
            "retry_discord_request": forbidden_send,
            "release_order_slot": release_order_slot,
        }
        process_order = load_process_order(namespace)

        await process_order(message)

        self.assertEqual(order.status, "ERROR")
        self.assertEqual(order.error_type, "ProviderOperationRejectedNoEffect")
        self.assertEqual(order.error_stage, "create_thread")
        self.assertGreaterEqual(saved_statuses.count("ERROR"), 1)
        self.assertNotIn("INTERRUPTED", saved_statuses)
        self.assertEqual(sends, [])
        self.assertEqual(lease_events.count(("stop",)), 1)
        self.assertEqual(releases, [(message.id, message.author.id)])
        self.assertEqual(active_orders, set())
        self.assertEqual(active_clients[123], 0)


    async def test_uncertain_terminal_cas_after_completion_notice_does_not_retry_or_send_contradictory_notice(self):
        message = self.make_message()
        class FakeThread:
            id = 901

            def __init__(self):
                self.sent = []

            async def send(self, content):
                self.sent.append(content)

        thread = FakeThread()
        order = SimpleNamespace(
            order_id=82,
            client_id=123,
            source_channel_id=456,
            status="WAITING_TZ",
            error_type=None,
            error_stage=None,
            intake_state=None,
            site_url=None,
            task="Create a Discord bot",
        )
        active_orders = set()
        active_clients = {123: 1}
        released = []
        sent_completion_notices = []
        saved_statuses = []
        heartbeat_events = []

        class FakeLeaseContext:
            lost = False

            def start_heartbeat(self, worker_task):
                heartbeat_events.append(("started", worker_task is asyncio.current_task()))

            async def stop_heartbeat(self):
                heartbeat_events.append(("stopped",))

        lease_context = FakeLeaseContext()

        class FakeWriter:
            def __init__(self, _lease):
                self.finalization_attempted = False

            async def save(self, saved_order):
                saved_statuses.append(saved_order.status)
                if saved_order.status == "COMPLETED":
                    self.finalization_attempted = True
                    raise OrderLeaseFinalizationUncertain(
                        "terminal commit acknowledgement lost"
                    )

        async def create_order(_message):
            return order, lease_context

        async def create_thread(_message, _order):
            return thread

        async def create_or_recover_thread(*_args, **_kwargs):
            return thread

        async def wait_for_message(*_args, **_kwargs):
            return SimpleNamespace(
                status="found",
                message=SimpleNamespace(
                    id=790,
                    content="Create a Discord bot",
                ),
            )

        async def discover(_order, _thread, task, *, order_writer):
            return task

        async def build_success(_order, _thread, *, order_writer):
            return True

        async def retry_discord_request(request, *args, **kwargs):
            return await request(*args, **kwargs)

        async def send_once(_thread, content, nonce):
            sent_completion_notices.append((content, nonce))
            return {"message_id": "notice-82", "channel_id": str(thread.id)}

        async def completion_notice(
            _writer, *, order_id, channel, bot_user_id, content, send_once,
            definitive_no_effect,
        ):
            self.assertEqual(order_id, order.order_id)
            self.assertIs(channel, thread)
            self.assertEqual(bot_user_id, 555)
            return await send_once(content, "nonce-82-901")

        def release_order_slot(message_id, client_id, orders, clients):
            released.append((message_id, client_id))
            orders.discard(message_id)
            clients[client_id] -= 1

        async def forbidden_follow_up(*_args, **_kwargs):
            raise AssertionError("post-delivery follow-up must not run after uncertain CAS")

        namespace = {
            "asyncio": asyncio,
            "discord": SimpleNamespace(Message=object),
            "GROX_OWNER_ID": 123,
            "active_orders": active_orders,
            "active_clients": active_clients,
            "create_order": create_order,
            "OrderLeaseWriter": FakeWriter,
            "OrderLeaseOwnershipLost": OrderLeaseOwnershipLost,
            "OrderLeaseFinalizationUncertain": OrderLeaseFinalizationUncertain,
            "OrderLeaseFinalizationPreparationFailed": OrderLeaseFinalizationPreparationFailed,
            "DiscordRetryAfterUnrepresentable": type("DiscordRetryAfterUnrepresentable", (Exception,), {}),
            "ProviderOperationOutcomeUnknown": type("ProviderOperationOutcomeUnknown", (Exception,), {}),
            "ProviderOperationRecoveryRequired": type("ProviderOperationRecoveryRequired", (Exception,), {}),
            "ProviderOperationRejectedNoEffect": type("ProviderOperationRejectedNoEffect", (Exception,), {}),
            "new_intake_state": lambda message_id: {
                "phase": "AWAITING_INITIAL",
                "last_message_id": message_id,
            },
            "validate_intake_state": lambda state: state,
            "record_client_message": lambda state, **kwargs: (
                {**state, "last_message_id": kwargs["message_id"]},
                "accepted",
            ),
            "create_or_recover_order_thread": create_or_recover_thread,
            "create_order_thread_with_retry": create_thread,
            "wait_for_next_client_message": wait_for_message,
            "discover_requirements": discover,
            "extract_budget": lambda _task: 0,
            "is_website_project": lambda _task: False,
            "is_software_bot_project": lambda _task: True,
            "detect_bot_platform": lambda _task: "Discord",
            "build_and_deploy_software_bot": build_success,
            "retry_discord_request": retry_discord_request,
            "send_order_completion_notice": completion_notice,
            "send_discord_message_once": send_once,
            "discord_notification_definitive_no_effect": lambda _error: False,
            "completed_message": lambda saved_order: f"completed {saved_order.order_id}",
            "bot": SimpleNamespace(user=SimpleNamespace(id=555)),
            "release_order_slot": release_order_slot,
            "post_delivery_conversation": forbidden_follow_up,
            "MAX_TASK_LENGTH": 5000,
            "CLIENT_TIMEOUT": 10,
            "RECOVERABLE_DEPLOYMENT_ERROR_STAGES": set(),
        }
        process_order = load_process_order(namespace)

        await process_order(message)

        self.assertEqual(saved_statuses[-1], "COMPLETED")
        self.assertEqual(saved_statuses.count("COMPLETED"), 1)
        self.assertEqual(sent_completion_notices, [("completed 82", "nonce-82-901")])
        self.assertEqual(released, [(message.id, message.author.id)])
        self.assertEqual(heartbeat_events.count(("started", True)), 1)
        self.assertEqual(heartbeat_events.count(("stopped",)), 1)
        self.assertEqual(active_orders, set())
        self.assertEqual(active_clients[123], 0)
        self.assertEqual(order.status, "COMPLETED")


    async def test_recoverable_build_exception_remains_interrupted(self):
        message = self.make_message()
        class FakeThread:
            id = 901

            def __init__(self):
                self.sent = []

            async def send(self, content):
                self.sent.append(content)

        thread = FakeThread()
        order = SimpleNamespace(
            order_id=82,
            client_id=123,
            source_channel_id=456,
            status="WAITING_TZ",
            error_type=None,
            error_stage=None,
            intake_state=None,
            site_url=None,
            task="Create a Discord bot",
        )
        active_orders = set()
        active_clients = {123: 1}
        released = []
        sent_completion_notices = []
        saved_statuses = []
        heartbeat_events = []

        class FakeLeaseContext:
            lost = False

            def start_heartbeat(self, worker_task):
                heartbeat_events.append(("started", worker_task is asyncio.current_task()))

            async def stop_heartbeat(self):
                heartbeat_events.append(("stopped",))

        lease_context = FakeLeaseContext()

        class FakeWriter:
            def __init__(self, _lease):
                self.finalization_attempted = False

            async def save(self, saved_order):
                saved_statuses.append(saved_order.status)
                if saved_order.status in {"INTERRUPTED", "ERROR", "COMPLETED"}:
                    self.finalization_attempted = True

        async def create_order(_message):
            return order, lease_context

        async def create_thread(_message, _order):
            return thread

        async def create_or_recover_thread(*_args, **_kwargs):
            return thread

        async def wait_for_message(*_args, **_kwargs):
            return SimpleNamespace(
                status="found",
                message=SimpleNamespace(
                    id=790,
                    content="Create a Discord bot",
                ),
            )

        async def discover(_order, _thread, task, *, order_writer):
            return task

        async def build_success(_order, _thread, *, order_writer):
            order.error_type = "RuntimeError"
            order.error_stage = "persist_render_identity"
            raise RuntimeError("temporary credential lookup failure")

        async def retry_discord_request(request, *args, **kwargs):
            return await request(*args, **kwargs)

        async def send_once(_thread, content, nonce):
            sent_completion_notices.append((content, nonce))
            return {"message_id": "notice-82", "channel_id": str(thread.id)}

        async def completion_notice(
            _writer, *, order_id, channel, bot_user_id, content, send_once,
            definitive_no_effect,
        ):
            self.assertEqual(order_id, order.order_id)
            self.assertIs(channel, thread)
            self.assertEqual(bot_user_id, 555)
            return await send_once(content, "nonce-82-901")

        def release_order_slot(message_id, client_id, orders, clients):
            released.append((message_id, client_id))
            orders.discard(message_id)
            clients[client_id] -= 1

        async def forbidden_follow_up(*_args, **_kwargs):
            raise AssertionError("post-delivery follow-up must not run after uncertain CAS")

        namespace = {
            "asyncio": asyncio,
            "discord": SimpleNamespace(Message=object),
            "GROX_OWNER_ID": 123,
            "active_orders": active_orders,
            "active_clients": active_clients,
            "create_order": create_order,
            "OrderLeaseWriter": FakeWriter,
            "OrderLeaseOwnershipLost": OrderLeaseOwnershipLost,
            "OrderLeaseFinalizationUncertain": OrderLeaseFinalizationUncertain,
            "OrderLeaseFinalizationPreparationFailed": OrderLeaseFinalizationPreparationFailed,
            "DiscordRetryAfterUnrepresentable": type("DiscordRetryAfterUnrepresentable", (Exception,), {}),
            "ProviderOperationOutcomeUnknown": type("ProviderOperationOutcomeUnknown", (Exception,), {}),
            "ProviderOperationRecoveryRequired": type("ProviderOperationRecoveryRequired", (Exception,), {}),
            "ProviderOperationRejectedNoEffect": type("ProviderOperationRejectedNoEffect", (Exception,), {}),
            "new_intake_state": lambda message_id: {
                "phase": "AWAITING_INITIAL",
                "last_message_id": message_id,
            },
            "validate_intake_state": lambda state: state,
            "record_client_message": lambda state, **kwargs: (
                {**state, "last_message_id": kwargs["message_id"]},
                "accepted",
            ),
            "create_or_recover_order_thread": create_or_recover_thread,
            "create_order_thread_with_retry": create_thread,
            "wait_for_next_client_message": wait_for_message,
            "discover_requirements": discover,
            "extract_budget": lambda _task: 0,
            "is_website_project": lambda _task: False,
            "is_software_bot_project": lambda _task: True,
            "detect_bot_platform": lambda _task: "Discord",
            "build_and_deploy_software_bot": build_success,
            "retry_discord_request": retry_discord_request,
            "send_order_completion_notice": completion_notice,
            "send_discord_message_once": send_once,
            "discord_notification_definitive_no_effect": lambda _error: False,
            "completed_message": lambda saved_order: f"completed {saved_order.order_id}",
            "bot": SimpleNamespace(user=SimpleNamespace(id=555)),
            "release_order_slot": release_order_slot,
            "post_delivery_conversation": forbidden_follow_up,
            "MAX_TASK_LENGTH": 5000,
            "CLIENT_TIMEOUT": 10,
            "RECOVERABLE_DEPLOYMENT_ERROR_STAGES": {"persist_render_identity"},
        }
        process_order = load_process_order(namespace)

        await process_order(message)

        self.assertEqual(saved_statuses, ["IN_PROGRESS", "INTERRUPTED"])
        self.assertEqual(sent_completion_notices, [])
        self.assertEqual(released, [(message.id, message.author.id)])
        self.assertEqual(heartbeat_events.count(("started", True)), 1)
        self.assertEqual(heartbeat_events.count(("stopped",)), 1)
        self.assertEqual(active_orders, set())
        self.assertEqual(active_clients[123], 0)
        self.assertEqual(order.status, "INTERRUPTED")
        self.assertEqual(order.error_type, "RuntimeError")
        self.assertEqual(order.error_stage, "persist_render_identity")


    async def test_cancellation_during_final_heartbeat_stop_still_releases_order_slot(self):
        message = self.make_message()
        class FakeThread:
            id = 901

            def __init__(self):
                self.sent = []

            async def send(self, content):
                self.sent.append(content)

        thread = FakeThread()
        order = SimpleNamespace(
            order_id=82,
            client_id=123,
            source_channel_id=456,
            status="WAITING_TZ",
            error_type=None,
            error_stage=None,
            intake_state=None,
            site_url=None,
            task="Create a Discord bot",
        )
        active_orders = set()
        active_clients = {123: 1}
        released = []
        sent_completion_notices = []
        saved_statuses = []
        heartbeat_events = []

        class FakeLeaseContext:
            lost = False

            def start_heartbeat(self, worker_task):
                heartbeat_events.append(("started", worker_task is asyncio.current_task()))

            async def stop_heartbeat(self):
                heartbeat_events.append(("stopped",))
                if heartbeat_events.count(("stopped",)) == 1:
                    raise asyncio.CancelledError()

        lease_context = FakeLeaseContext()

        class FakeWriter:
            def __init__(self, _lease):
                self.finalization_attempted = False

            async def save(self, saved_order):
                saved_statuses.append(saved_order.status)
                if saved_order.status == "COMPLETED":
                    self.finalization_attempted = True
                    return

        async def create_order(_message):
            return order, lease_context

        async def create_thread(_message, _order):
            return thread

        async def create_or_recover_thread(*_args, **_kwargs):
            return thread

        async def wait_for_message(*_args, **_kwargs):
            return SimpleNamespace(
                status="found",
                message=SimpleNamespace(
                    id=790,
                    content="Create a Discord bot",
                ),
            )

        async def discover(_order, _thread, task, *, order_writer):
            return task

        async def build_success(_order, _thread, *, order_writer):
            return True

        async def retry_discord_request(request, *args, **kwargs):
            return await request(*args, **kwargs)

        async def send_once(_thread, content, nonce):
            sent_completion_notices.append((content, nonce))
            return {"message_id": "notice-82", "channel_id": str(thread.id)}

        async def completion_notice(
            _writer, *, order_id, channel, bot_user_id, content, send_once,
            definitive_no_effect,
        ):
            self.assertEqual(order_id, order.order_id)
            self.assertIs(channel, thread)
            self.assertEqual(bot_user_id, 555)
            return await send_once(content, "nonce-82-901")

        def release_order_slot(message_id, client_id, orders, clients):
            released.append((message_id, client_id))
            orders.discard(message_id)
            clients[client_id] -= 1

        async def forbidden_follow_up(*_args, **_kwargs):
            raise AssertionError("post-delivery follow-up must not run after uncertain CAS")

        namespace = {
            "asyncio": asyncio,
            "discord": SimpleNamespace(Message=object),
            "GROX_OWNER_ID": 123,
            "active_orders": active_orders,
            "active_clients": active_clients,
            "create_order": create_order,
            "OrderLeaseWriter": FakeWriter,
            "OrderLeaseOwnershipLost": OrderLeaseOwnershipLost,
            "OrderLeaseFinalizationUncertain": OrderLeaseFinalizationUncertain,
            "OrderLeaseFinalizationPreparationFailed": OrderLeaseFinalizationPreparationFailed,
            "DiscordRetryAfterUnrepresentable": type("DiscordRetryAfterUnrepresentable", (Exception,), {}),
            "ProviderOperationOutcomeUnknown": type("ProviderOperationOutcomeUnknown", (Exception,), {}),
            "ProviderOperationRecoveryRequired": type("ProviderOperationRecoveryRequired", (Exception,), {}),
            "ProviderOperationRejectedNoEffect": type("ProviderOperationRejectedNoEffect", (Exception,), {}),
            "new_intake_state": lambda message_id: {
                "phase": "AWAITING_INITIAL",
                "last_message_id": message_id,
            },
            "validate_intake_state": lambda state: state,
            "record_client_message": lambda state, **kwargs: (
                {**state, "last_message_id": kwargs["message_id"]},
                "accepted",
            ),
            "create_or_recover_order_thread": create_or_recover_thread,
            "create_order_thread_with_retry": create_thread,
            "wait_for_next_client_message": wait_for_message,
            "discover_requirements": discover,
            "extract_budget": lambda _task: 0,
            "is_website_project": lambda _task: False,
            "is_software_bot_project": lambda _task: True,
            "detect_bot_platform": lambda _task: "Discord",
            "build_and_deploy_software_bot": build_success,
            "retry_discord_request": retry_discord_request,
            "send_order_completion_notice": completion_notice,
            "send_discord_message_once": send_once,
            "discord_notification_definitive_no_effect": lambda _error: False,
            "completed_message": lambda saved_order: f"completed {saved_order.order_id}",
            "bot": SimpleNamespace(user=SimpleNamespace(id=555)),
            "release_order_slot": release_order_slot,
            "post_delivery_conversation": forbidden_follow_up,
            "MAX_TASK_LENGTH": 5000,
            "CLIENT_TIMEOUT": 10,
            "RECOVERABLE_DEPLOYMENT_ERROR_STAGES": set(),
        }
        process_order = load_process_order(namespace)

        with self.assertRaises(asyncio.CancelledError):
            await process_order(message)

        self.assertEqual(saved_statuses[-1], "COMPLETED")
        self.assertEqual(saved_statuses.count("COMPLETED"), 1)
        self.assertEqual(sent_completion_notices, [("completed 82", "nonce-82-901")])
        self.assertEqual(released, [(message.id, message.author.id)])
        self.assertEqual(heartbeat_events.count(("started", True)), 1)
        self.assertEqual(heartbeat_events.count(("stopped",)), 2)
        self.assertEqual(active_orders, set())
        self.assertEqual(active_clients[123], 0)
        self.assertEqual(order.status, "COMPLETED")


    async def test_cancellation_during_final_persistence_still_releases_order_slot(self):
        message = self.make_message()
        class FakeThread:
            id = 901

            def __init__(self):
                self.sent = []

            async def send(self, content):
                self.sent.append(content)

        thread = FakeThread()
        order = SimpleNamespace(
            order_id=82,
            client_id=123,
            source_channel_id=456,
            status="WAITING_TZ",
            error_type=None,
            error_stage=None,
            intake_state=None,
            site_url=None,
            task="Create a Discord bot",
        )
        active_orders = set()
        active_clients = {123: 1}
        released = []
        sent_completion_notices = []
        saved_statuses = []
        heartbeat_events = []

        class FakeLeaseContext:
            lost = False

            def start_heartbeat(self, worker_task):
                heartbeat_events.append(("started", worker_task is asyncio.current_task()))

            async def stop_heartbeat(self):
                heartbeat_events.append(("stopped",))

        lease_context = FakeLeaseContext()

        class FakeWriter:
            def __init__(self, _lease):
                self.finalization_attempted = False

            async def save(self, saved_order):
                saved_statuses.append(saved_order.status)
                if saved_order.status == "ERROR":
                    raise asyncio.CancelledError()
                if saved_order.status == "COMPLETED":
                    self.finalization_attempted = True
                    return

        async def create_order(_message):
            return order, lease_context

        async def create_thread(_message, _order):
            return thread

        async def create_or_recover_thread(*_args, **_kwargs):
            return thread

        async def wait_for_message(*_args, **_kwargs):
            return SimpleNamespace(
                status="found",
                message=SimpleNamespace(
                    id=790,
                    content="Create a Discord bot",
                ),
            )

        async def discover(_order, _thread, task, *, order_writer):
            return task

        async def build_success(_order, _thread, *, order_writer):
            return False

        async def retry_discord_request(request, *args, **kwargs):
            return await request(*args, **kwargs)

        async def send_once(_thread, content, nonce):
            sent_completion_notices.append((content, nonce))
            return {"message_id": "notice-82", "channel_id": str(thread.id)}

        async def completion_notice(
            _writer, *, order_id, channel, bot_user_id, content, send_once,
            definitive_no_effect,
        ):
            self.assertEqual(order_id, order.order_id)
            self.assertIs(channel, thread)
            self.assertEqual(bot_user_id, 555)
            return await send_once(content, "nonce-82-901")

        def release_order_slot(message_id, client_id, orders, clients):
            released.append((message_id, client_id))
            orders.discard(message_id)
            clients[client_id] -= 1

        async def forbidden_follow_up(*_args, **_kwargs):
            raise AssertionError("post-delivery follow-up must not run after uncertain CAS")

        namespace = {
            "asyncio": asyncio,
            "discord": SimpleNamespace(Message=object),
            "GROX_OWNER_ID": 123,
            "active_orders": active_orders,
            "active_clients": active_clients,
            "create_order": create_order,
            "OrderLeaseWriter": FakeWriter,
            "OrderLeaseOwnershipLost": OrderLeaseOwnershipLost,
            "OrderLeaseFinalizationUncertain": OrderLeaseFinalizationUncertain,
            "OrderLeaseFinalizationPreparationFailed": OrderLeaseFinalizationPreparationFailed,
            "DiscordRetryAfterUnrepresentable": type("DiscordRetryAfterUnrepresentable", (Exception,), {}),
            "ProviderOperationOutcomeUnknown": type("ProviderOperationOutcomeUnknown", (Exception,), {}),
            "ProviderOperationRecoveryRequired": type("ProviderOperationRecoveryRequired", (Exception,), {}),
            "ProviderOperationRejectedNoEffect": type("ProviderOperationRejectedNoEffect", (Exception,), {}),
            "new_intake_state": lambda message_id: {
                "phase": "AWAITING_INITIAL",
                "last_message_id": message_id,
            },
            "validate_intake_state": lambda state: state,
            "record_client_message": lambda state, **kwargs: (
                {**state, "last_message_id": kwargs["message_id"]},
                "accepted",
            ),
            "create_or_recover_order_thread": create_or_recover_thread,
            "create_order_thread_with_retry": create_thread,
            "wait_for_next_client_message": wait_for_message,
            "discover_requirements": discover,
            "extract_budget": lambda _task: 0,
            "is_website_project": lambda _task: False,
            "is_software_bot_project": lambda _task: True,
            "detect_bot_platform": lambda _task: "Discord",
            "build_and_deploy_software_bot": build_success,
            "retry_discord_request": retry_discord_request,
            "send_order_completion_notice": completion_notice,
            "send_discord_message_once": send_once,
            "discord_notification_definitive_no_effect": lambda _error: False,
            "completed_message": lambda saved_order: f"completed {saved_order.order_id}",
            "bot": SimpleNamespace(user=SimpleNamespace(id=555)),
            "release_order_slot": release_order_slot,
            "post_delivery_conversation": forbidden_follow_up,
            "MAX_TASK_LENGTH": 5000,
            "CLIENT_TIMEOUT": 10,
            "RECOVERABLE_DEPLOYMENT_ERROR_STAGES": set(),
        }
        process_order = load_process_order(namespace)

        with self.assertRaises(asyncio.CancelledError):
            await process_order(message)

        self.assertEqual(saved_statuses[-1], "ERROR")
        self.assertEqual(saved_statuses.count("ERROR"), 1)
        self.assertEqual(sent_completion_notices, [])
        self.assertEqual(released, [(message.id, message.author.id)])
        self.assertEqual(heartbeat_events.count(("started", True)), 1)
        self.assertEqual(heartbeat_events.count(("stopped",)), 1)
        self.assertEqual(active_orders, set())
        self.assertEqual(active_clients[123], 0)
        self.assertEqual(order.status, "ERROR")


    def test_recoverable_stages_include_durable_provider_recovery_points(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        assignment = next(
            node for node in tree.body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name)
                and target.id == "RECOVERABLE_DEPLOYMENT_ERROR_STAGES"
                for target in node.targets
            )
        )
        actual = frozenset(ast.literal_eval(assignment.value.args[0]))
        expected = {
            "github_publish_intent",
            "persist_project_identity",
            "persist_published_commit",
            "persist_render_identity",
            "persist_render_service_name",
            "render_create_operation_intent",
            "render_create_outcome_unknown",
            "render_create_reconciliation_required",
        }
        self.assertTrue(expected.issubset(actual))


if __name__ == "__main__":
    unittest.main()
