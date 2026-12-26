"""Behavioral tests for deployment-resume terminal finalization."""

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
import unittest


SOURCE = Path(__file__).resolve().parents[1] / "main.py"


class OrderLeaseFinalizationUncertain(RuntimeError):
    pass


class OrderLeaseFinalizationPreparationFailed(RuntimeError):
    pass


class OrderLeaseOwnershipLost(RuntimeError):
    pass


def load_resume_worker(namespace):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "resume_interrupted_deployment"
    )
    module = ast.fix_missing_locations(
        ast.Module(body=[function], type_ignores=[])
    )
    exec(compile(module, str(SOURCE), "exec"), namespace)
    return namespace["resume_interrupted_deployment"]


class ResumeInterruptedDeploymentRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_uncertain_terminal_cas_after_notice_does_not_retry_or_send_contradictory_notice(self):
        order = SimpleNamespace(
            order_id=81,
            discord_message_id=810,
            client_id=123,
            status="INTERRUPTED",
            error_type="PreviousDeploymentInterruption",
            error_stage="render_readiness",
        )
        thread = SimpleNamespace(id=9001)
        events = []
        sent_notices = []
        saved_statuses = []
        released = []

        class FakeLeaseContext:
            def start_heartbeat(self, worker_task):
                events.append(("heartbeat_started", worker_task is asyncio.current_task()))

            async def stop_heartbeat(self):
                events.append(("heartbeat_stopped",))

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

        async def send_once(content, nonce):
            sent_notices.append((content, nonce))
            return {"message_id": "notice-1", "channel_id": str(thread.id)}

        async def completion_notice(
            _writer, *, order_id, channel, bot_user_id, content, send_once,
            definitive_no_effect, history_limit=None, reconcile_planned=False,
        ):
            self.assertEqual(order_id, order.order_id)
            self.assertIs(channel, thread)
            self.assertEqual(bot_user_id, 555)
            self.assertTrue(reconcile_planned)
            return await send_once(content, "nonce-81-9001")

        async def build_success(_order, _thread, *, order_writer):
            self.assertIsNotNone(order_writer)
            return True

        def release_order_slot(message_id, client_id, active_orders, active_clients):
            released.append((message_id, client_id))
            events.append(("slot_released",))

        async def forbidden_follow_up(*_args, **_kwargs):
            raise AssertionError("post-delivery conversation must not run after uncertain CAS")

        namespace = {
            "asyncio": asyncio,
            "Order": object,
            "discord": SimpleNamespace(Thread=object),
            "OrderLeaseWriter": FakeWriter,
            "OrderLeaseFinalizationPreparationFailed": OrderLeaseFinalizationPreparationFailed,
            "OrderLeaseFinalizationUncertain": OrderLeaseFinalizationUncertain,
            "OrderLeaseOwnershipLost": OrderLeaseOwnershipLost,
            "build_and_deploy_software_bot": build_success,
            "send_order_completion_notice": completion_notice,
            "send_discord_message_once": send_once,
            "discord_notification_definitive_no_effect": lambda _error: False,
            "completed_message": lambda saved_order: f"completed {saved_order.order_id}",
            "bot": SimpleNamespace(user=SimpleNamespace(id=555)),
            "release_order_slot": release_order_slot,
            "active_orders": set(),
            "active_clients": {},
            "post_delivery_conversation": forbidden_follow_up,
            "safe_exception": lambda error: type(error).__name__,
        }
        worker = load_resume_worker(namespace)

        await worker(order, thread, lease_context=lease_context)

        self.assertEqual(saved_statuses, ["IN_PROGRESS", "COMPLETED"])
        self.assertEqual(sent_notices, [("completed 81", "nonce-81-9001")])
        self.assertEqual(released, [(810, 123)])
        self.assertEqual(events.count(("heartbeat_started", True)), 1)
        self.assertEqual(events.count(("heartbeat_stopped",)), 1)
        self.assertEqual(events.count(("slot_released",)), 1)
        self.assertEqual(order.status, "COMPLETED")
        self.assertEqual(order.error_stage, "discord_completion_notice")


    async def test_cancellation_during_final_heartbeat_stop_still_releases_order_slot(self):
        order = SimpleNamespace(
            order_id=82,
            discord_message_id=820,
            client_id=124,
            status="INTERRUPTED",
            error_type=None,
            error_stage="previous_failure",
        )
        saved_statuses = []
        released = []

        class FakeLeaseContext:
            def start_heartbeat(self, worker_task):
                self.worker_task = worker_task

            async def stop_heartbeat(self):
                raise asyncio.CancelledError()

        class FakeWriter:
            def __init__(self, _lease):
                pass

            async def save(self, saved_order):
                saved_statuses.append(saved_order.status)

        async def build_failure(_order, _thread, *, order_writer):
            self.assertIsNotNone(order_writer)
            return False

        def release_order_slot(message_id, client_id, active_orders, active_clients):
            released.append((message_id, client_id))

        namespace = {
            "asyncio": asyncio,
            "Order": object,
            "discord": SimpleNamespace(Thread=object),
            "OrderLeaseWriter": FakeWriter,
            "OrderLeaseFinalizationPreparationFailed": OrderLeaseFinalizationPreparationFailed,
            "OrderLeaseFinalizationUncertain": OrderLeaseFinalizationUncertain,
            "OrderLeaseOwnershipLost": OrderLeaseOwnershipLost,
            "DiscordRetryAfterUnrepresentable": type("DiscordRetryAfterUnrepresentable", (Exception,), {}),
            "ProviderOperationOutcomeUnknown": type("ProviderOperationOutcomeUnknown", (Exception,), {}),
            "ProviderOperationRecoveryRequired": type("ProviderOperationRecoveryRequired", (Exception,), {}),
            "RECOVERABLE_DEPLOYMENT_ERROR_STAGES": set(),
            "build_and_deploy_software_bot": build_failure,
            "release_order_slot": release_order_slot,
            "active_orders": {820},
            "active_clients": {124: 1},
            "safe_exception": lambda error: type(error).__name__,
        }
        worker = load_resume_worker(namespace)

        with self.assertRaises(asyncio.CancelledError):
            await worker(
                order,
                SimpleNamespace(id=9002),
                lease_context=FakeLeaseContext(),
            )

        self.assertEqual(saved_statuses, ["IN_PROGRESS", "ERROR"])
        self.assertEqual(released, [(820, 124)])


    async def test_recoverable_build_exception_remains_interrupted(self):
        order = SimpleNamespace(
            order_id=83,
            discord_message_id=830,
            client_id=125,
            status="INTERRUPTED",
            error_type=None,
            error_stage=None,
        )
        thread = SimpleNamespace(id=9003)
        saved_statuses = []
        released = []
        heartbeat_events = []

        class FakeLeaseContext:
            def start_heartbeat(self, worker_task):
                heartbeat_events.append(("started", worker_task is asyncio.current_task()))

            async def stop_heartbeat(self):
                heartbeat_events.append(("stopped",))

        class FakeWriter:
            def __init__(self, _lease):
                pass

            async def save(self, saved_order):
                saved_statuses.append(saved_order.status)

        async def build_failure(_order, _thread, *, order_writer):
            self.assertIsNotNone(order_writer)
            order.error_type = "RuntimeError"
            order.error_stage = "persist_render_identity"
            raise RuntimeError("temporary credential lookup failure")

        def release_order_slot(message_id, client_id, active_orders, active_clients):
            released.append((message_id, client_id))

        namespace = {
            "asyncio": asyncio,
            "Order": object,
            "discord": SimpleNamespace(Thread=object),
            "OrderLeaseWriter": FakeWriter,
            "OrderLeaseFinalizationPreparationFailed": OrderLeaseFinalizationPreparationFailed,
            "OrderLeaseFinalizationUncertain": OrderLeaseFinalizationUncertain,
            "OrderLeaseOwnershipLost": OrderLeaseOwnershipLost,
            "build_and_deploy_software_bot": build_failure,
            "RECOVERABLE_DEPLOYMENT_ERROR_STAGES": {"persist_render_identity"},
            "release_order_slot": release_order_slot,
            "active_orders": {830},
            "active_clients": {125: 1},
            "safe_exception": lambda error: type(error).__name__,
        }
        worker = load_resume_worker(namespace)

        await worker(order, thread, lease_context=FakeLeaseContext())

        self.assertEqual(saved_statuses, ["IN_PROGRESS", "INTERRUPTED"])
        self.assertEqual(order.status, "INTERRUPTED")
        self.assertEqual(order.error_type, "RuntimeError")
        self.assertEqual(order.error_stage, "persist_render_identity")
        self.assertEqual(heartbeat_events.count(("started", True)), 1)
        self.assertEqual(heartbeat_events.count(("stopped",)), 1)
        self.assertEqual(released, [(830, 125)])


    async def test_recoverable_false_result_remains_interrupted(self):
        order = SimpleNamespace(
            order_id=84,
            discord_message_id=840,
            client_id=126,
            status="INTERRUPTED",
            error_type=None,
            error_stage=None,
        )
        saved_statuses = []
        released = []
        heartbeat_events = []

        class FakeLeaseContext:
            def start_heartbeat(self, worker_task):
                heartbeat_events.append(("started", worker_task is asyncio.current_task()))

            async def stop_heartbeat(self):
                heartbeat_events.append(("stopped",))

        class FakeWriter:
            def __init__(self, _lease):
                pass

            async def save(self, saved_order):
                saved_statuses.append(saved_order.status)

        async def build_failure(_order, _thread, *, order_writer):
            self.assertIsNotNone(order_writer)
            order.error_type = "ProviderOperationRecoveryRequired"
            order.error_stage = "render_create_outcome_unknown"
            return False

        def release_order_slot(message_id, client_id, active_orders, active_clients):
            released.append((message_id, client_id))

        namespace = {
            "asyncio": asyncio,
            "Order": object,
            "discord": SimpleNamespace(Thread=object),
            "OrderLeaseWriter": FakeWriter,
            "OrderLeaseFinalizationPreparationFailed": OrderLeaseFinalizationPreparationFailed,
            "OrderLeaseFinalizationUncertain": OrderLeaseFinalizationUncertain,
            "OrderLeaseOwnershipLost": OrderLeaseOwnershipLost,
            "DiscordRetryAfterUnrepresentable": type("DiscordRetryAfterUnrepresentable", (Exception,), {}),
            "ProviderOperationOutcomeUnknown": type("ProviderOperationOutcomeUnknown", (Exception,), {}),
            "ProviderOperationRecoveryRequired": type("ProviderOperationRecoveryRequired", (Exception,), {}),
            "RECOVERABLE_DEPLOYMENT_ERROR_STAGES": {"render_create_outcome_unknown"},
            "build_and_deploy_software_bot": build_failure,
            "release_order_slot": release_order_slot,
            "active_orders": {840},
            "active_clients": {126: 1},
            "safe_exception": lambda error: type(error).__name__,
        }
        worker = load_resume_worker(namespace)

        await worker(order, SimpleNamespace(id=9004), lease_context=FakeLeaseContext())

        self.assertEqual(saved_statuses, ["IN_PROGRESS", "INTERRUPTED"])
        self.assertEqual(order.status, "INTERRUPTED")
        self.assertEqual(order.error_type, "ProviderOperationRecoveryRequired")
        self.assertEqual(order.error_stage, "render_create_outcome_unknown")
        self.assertEqual(heartbeat_events.count(("started", True)), 1)
        self.assertEqual(heartbeat_events.count(("stopped",)), 1)
        self.assertEqual(released, [(840, 126)])


if __name__ == "__main__":
    unittest.main()
