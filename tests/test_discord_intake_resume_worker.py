"""Behavioral tests for the durable intake recovery worker."""
import ast
import asyncio
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import unittest

from discord_intake_recovery import DiscordIntakeRecoveryUnresolved
from discord_intake_state import new_intake_state, record_client_message


SOURCE = Path(__file__).resolve().parents[1] / "main.py"


class OrderLeaseFinalizationUncertain(RuntimeError):
    pass


class OrderLeaseFinalizationPreparationFailed(RuntimeError):
    pass
TREE = ast.parse(SOURCE.read_text(encoding="utf-8"))
WORKER = next(
    node for node in TREE.body
    if isinstance(node, ast.AsyncFunctionDef)
    and node.name == "resume_interrupted_intake"
)
MODULE = ast.fix_missing_locations(ast.Module(body=[WORKER], type_ignores=[]))


class FakeLeaseContext:
    def __init__(self):
        self.started = []
        self.stopped = 0

    def start_heartbeat(self, task):
        self.started.append(task)

    async def stop_heartbeat(self):
        self.stopped += 1


class FakeOrderWriter:
    def __init__(self, _lease_context, uncertain_finalization=False):
        self.snapshots = []
        self.terminal_status = None
        self.uncertain_finalization = uncertain_finalization

    async def save(self, order):
        self.snapshots.append({
            "status": order.status,
            "task": order.task,
            "intake_state": deepcopy(order.intake_state),
        })
        if self.uncertain_finalization and order.status in {
            "COMPLETED", "ERROR", "EXPIRED", "CANCELLED", "QA_FAILED",
            "UNSUPPORTED", "INTERRUPTED",
        }:
            raise OrderLeaseFinalizationUncertain("terminal commit acknowledgement lost")


class IntakeResumeWorkerBehaviorTests(unittest.IsolatedAsyncioTestCase):
    def make_worker(self, lookup, discovery, *, uncertain_finalization=False):
        writer_instances = []

        class RecordingOrderWriter(FakeOrderWriter):
            def __init__(self, lease_context):
                super().__init__(lease_context, uncertain_finalization=uncertain_finalization)
                writer_instances.append(self)

        namespace = {
            "asyncio": asyncio,
            "Order": type("Order", (), {}),
            "discord": SimpleNamespace(Thread=object),
            "bot": SimpleNamespace(user=SimpleNamespace(id=987654321098765432)),
            "OrderLeaseWriter": RecordingOrderWriter,
            "validate_intake_state": __import__(
                "discord_intake_state"
            ).validate_intake_state,
            "wait_for_next_client_message": lookup,
            "CLIENT_TIMEOUT": 30,
            "DiscordIntakeRecoveryUnresolved": DiscordIntakeRecoveryUnresolved,
            "record_client_message": record_client_message,
            "MAX_TASK_LENGTH": 1000,
            "notify_order_progress": self.noop,
            "discover_requirements": discovery,
            "OrderLeaseOwnershipLost": type("OrderLeaseOwnershipLost", (RuntimeError,), {}),
            "OrderLeaseFinalizationUncertain": OrderLeaseFinalizationUncertain,
            "OrderLeaseFinalizationPreparationFailed": OrderLeaseFinalizationPreparationFailed,
            "ProviderOperationOutcomeUnknown": type("ProviderOperationOutcomeUnknown", (RuntimeError,), {}),
            "ProviderOperationRecoveryRequired": type("ProviderOperationRecoveryRequired", (RuntimeError,), {}),
            "safe_exception": lambda error: type(error).__name__,
            "release_order_slot": lambda *args: None,
            "active_orders": set(),
            "active_clients": {},
        }
        exec(compile(MODULE, str(SOURCE), "exec"), namespace)
        worker = namespace["resume_interrupted_intake"]
        worker.writer_instances = writer_instances
        return worker

    async def noop(self, *args, **kwargs):
        return None

    def make_order(self, state):
        return SimpleNamespace(
            order_id=71,
            status="INTERRUPTED",
            error_type="old",
            error_stage="old",
            intake_state=state,
            source_channel_id=123456789012345678,
            client_id=234567890123456789,
            discord_message_id=345678901234567890,
            task="",
        )

    async def test_first_message_is_saved_before_discovery(self):
        source_id = 345678901234567890
        message_id = source_id + 10
        order = self.make_order(new_intake_state(source_id))
        thread = SimpleNamespace(id=source_id, parent_id=order.source_channel_id)
        calls = []

        async def lookup(*args, **kwargs):
            return SimpleNamespace(
                status="found",
                message=SimpleNamespace(id=message_id, content="  Build a Discord bot  "),
            )

        async def discovery(received_order, received_thread, first_message, *, order_writer):
            calls.append((first_message, received_order.intake_state["phase"], len(order_writer.snapshots)))
            return None

        lease = FakeLeaseContext()
        worker = self.make_worker(lookup, discovery)
        await worker(order, thread, lease_context=lease)

        self.assertEqual(calls, [("Build a Discord bot", "PROCESSING", 2)])
        self.assertEqual(order.intake_state["first_task_message_id"], message_id)
        self.assertEqual(order.intake_state["conversation"][0]["content"], "Build a Discord bot")
        self.assertEqual(lease.stopped, 1)

    async def test_uncertain_terminal_save_is_not_retried_or_rewritten(self):
        source_id = 345678901234567890
        message_id = source_id + 10
        order = self.make_order(new_intake_state(source_id))
        thread = SimpleNamespace(id=source_id, parent_id=order.source_channel_id)

        async def lookup(*args, **kwargs):
            return SimpleNamespace(
                status="found",
                message=SimpleNamespace(id=message_id, content="Build a Discord bot"),
            )

        async def discovery(*args, **kwargs):
            return None

        lease = FakeLeaseContext()
        worker = self.make_worker(lookup, discovery, uncertain_finalization=True)
        await worker(order, thread, lease_context=lease)

        writer = worker.writer_instances[0]
        self.assertEqual([item["status"] for item in writer.snapshots], [
            "IN_PROGRESS", "IN_PROGRESS", "ERROR"
        ])
        self.assertEqual(lease.stopped, 1)
        self.assertEqual(order.status, "ERROR")

    async def test_recovery_uses_saved_first_message_after_interruption(self):
        source_id = 345678901234567890
        message_id = source_id + 10
        state = new_intake_state(source_id)
        state, result = record_client_message(
            state, message_id=message_id, content="Build a Discord bot",
            max_length=1000,
        )
        self.assertEqual(result, "accepted")
        order = self.make_order(state)
        thread = SimpleNamespace(id=source_id, parent_id=order.source_channel_id)
        calls = []

        async def lookup(*args, **kwargs):
            self.fail("recovery with a saved first message must not wait for another message")

        async def discovery(received_order, received_thread, first_message, *, order_writer):
            calls.append((first_message, received_order.intake_state["phase"]))
            return None

        lease = FakeLeaseContext()
        worker = self.make_worker(lookup, discovery)
        await worker(order, thread, lease_context=lease)

        self.assertEqual(calls, [("Build a Discord bot", "PROCESSING")])
        self.assertEqual(order.intake_state["conversation"][0]["message_id"], message_id)
        self.assertEqual(lease.stopped, 1)

    async def test_initial_message_timeout_expires_order_without_discovery(self):
        source_id = 345678901234567890
        order = self.make_order(new_intake_state(source_id))
        thread = SimpleNamespace(id=source_id, parent_id=order.source_channel_id)
        discovery_calls = []

        async def lookup(*args, **kwargs):
            return SimpleNamespace(status="timeout", message=None)

        async def discovery(*args, **kwargs):
            discovery_calls.append(True)
            return "must not run"

        lease = FakeLeaseContext()
        worker = self.make_worker(lookup, discovery)
        await worker(order, thread, lease_context=lease)

        self.assertEqual(discovery_calls, [])
        self.assertEqual(order.status, "EXPIRED")
        self.assertEqual(
            [snapshot["status"] for snapshot in worker.writer_instances[0].snapshots],
            ["IN_PROGRESS", "EXPIRED"],
        )
        self.assertEqual(lease.stopped, 1)

    async def test_lease_ownership_loss_does_not_attempt_recovery_writes(self):
        source_id = 345678901234567890
        order = self.make_order(new_intake_state(source_id))
        thread = SimpleNamespace(id=source_id, parent_id=order.source_channel_id)
        discovery_calls = []

        async def lookup(*args, **kwargs):
            raise worker.__globals__["OrderLeaseOwnershipLost"]("lease lost")

        async def discovery(*args, **kwargs):
            discovery_calls.append(True)
            return "must not run"

        lease = FakeLeaseContext()
        worker = self.make_worker(lookup, discovery)
        worker.__globals__["OrderLeaseOwnershipLost"] = type(
            "OrderLeaseOwnershipLost", (RuntimeError,), {}
        )

        await worker(order, thread, lease_context=lease)

        # Only the initial IN_PROGRESS snapshot is allowed. Once the fenced
        # operation reports ownership loss, the worker must not write cleanup.
        self.assertEqual(len(worker.writer_instances), 1)
        self.assertEqual(
            [snapshot["status"] for snapshot in worker.writer_instances[0].snapshots],
            ["IN_PROGRESS"],
        )
        self.assertEqual(discovery_calls, [])
        self.assertEqual(order.status, "IN_PROGRESS")
        self.assertEqual(lease.stopped, 1)

    async def test_ambiguous_provider_outcome_preserves_interrupted_state(self):
        source_id = 345678901234567890
        order = self.make_order(new_intake_state(source_id))
        thread = SimpleNamespace(id=source_id, parent_id=order.source_channel_id)
        discovery_calls = []

        async def lookup(*args, **kwargs):
            raise worker.__globals__["ProviderOperationOutcomeUnknown"](
                "provider result is ambiguous"
            )

        async def discovery(*args, **kwargs):
            discovery_calls.append(True)
            return "must not run"

        lease = FakeLeaseContext()
        worker = self.make_worker(lookup, discovery)
        worker.__globals__["ProviderOperationOutcomeUnknown"] = type(
            "ProviderOperationOutcomeUnknown", (RuntimeError,), {}
        )

        await worker(order, thread, lease_context=lease)

        snapshots = worker.writer_instances[0].snapshots
        self.assertEqual(
            [snapshot["status"] for snapshot in snapshots],
            ["IN_PROGRESS", "INTERRUPTED"],
        )
        self.assertEqual(order.error_type, "ProviderOperationOutcomeUnknown")
        self.assertEqual(order.error_stage, "provider_recovery")
        self.assertEqual(discovery_calls, [])
        self.assertEqual(lease.stopped, 1)

    async def test_non_string_first_message_fails_closed_before_discovery(self):
        source_id = 345678901234567890
        order = self.make_order(new_intake_state(source_id))
        thread = SimpleNamespace(id=source_id, parent_id=order.source_channel_id)
        discovery_calls = []

        async def lookup(*args, **kwargs):
            return SimpleNamespace(
                status="found",
                message=SimpleNamespace(id=source_id + 1, content=None),
            )

        async def discovery(*args, **kwargs):
            discovery_calls.append(True)
            return "must not run"

        lease = FakeLeaseContext()
        worker = self.make_worker(lookup, discovery)
        await worker(order, thread, lease_context=lease)

        self.assertEqual(discovery_calls, [])
        self.assertEqual(order.status, "INTERRUPTED")
        self.assertEqual(order.intake_state["conversation"], [])
        self.assertEqual(lease.stopped, 1)


    async def test_cancellation_during_final_heartbeat_stop_still_releases_order_slot(self):
        source_id = 345678901234567890
        order = self.make_order(new_intake_state(source_id))
        thread = SimpleNamespace(id=source_id, parent_id=order.source_channel_id)
        released = []

        async def lookup(*args, **kwargs):
            return SimpleNamespace(status="timeout", message=None)

        async def discovery(*args, **kwargs):
            self.fail("discovery must not run after the initial-message timeout")

        class CancelledStopLease(FakeLeaseContext):
            async def stop_heartbeat(self):
                self.stopped += 1
                raise asyncio.CancelledError()

        lease = CancelledStopLease()
        worker = self.make_worker(lookup, discovery)
        worker.__globals__["release_order_slot"] = (
            lambda message_id, client_id, *_args: released.append((message_id, client_id))
        )

        with self.assertRaises(asyncio.CancelledError):
            await worker(order, thread, lease_context=lease)

        self.assertEqual(order.status, "EXPIRED")
        self.assertEqual(lease.stopped, 1)
        self.assertEqual(released, [(order.discord_message_id, order.client_id)])


if __name__ == "__main__":
    unittest.main()
