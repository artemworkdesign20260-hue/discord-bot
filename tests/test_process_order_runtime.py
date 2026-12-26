"""Behavioral tests for process_order lease and admission boundaries."""

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
import unittest


SOURCE = Path(__file__).resolve().parents[1] / "main.py"


class OrderLeaseOwnershipLost(Exception):
    pass


def load_process_order(namespace):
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


if __name__ == "__main__":
    unittest.main()
