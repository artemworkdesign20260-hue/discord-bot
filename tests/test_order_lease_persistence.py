from __future__ import annotations

import json
import unittest
from dataclasses import dataclass
from uuid import uuid4
from unittest.mock import patch

from order_lease_persistence import (
    OrderLeaseOwnershipLost,
    persist_active_order_snapshot,
)


@dataclass
class FakeOrder:
    order_id: int = 17
    discord_message_id: int = 27
    client_id: int = 37
    status: str = "IN_PROGRESS"
    client_name: str = "Тест"
    optional_value: str | None = None


class OrderLeasePersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_persists_complete_unicode_snapshot_with_fence(self):
        connection = object()
        owner = uuid4()
        order = FakeOrder(optional_value="дані")

        async def save(connection_arg, **kwargs):
            self.assertIs(connection_arg, connection)
            self.assertEqual(kwargs["order_id"], 17)
            self.assertEqual(kwargs["discord_message_id"], 27)
            self.assertEqual(kwargs["client_id"], 37)
            self.assertEqual(kwargs["status"], "IN_PROGRESS")
            self.assertEqual(kwargs["owner_id"], owner)
            self.assertEqual(kwargs["generation"], 4)
            self.assertEqual(json.loads(kwargs["payload"]), {
                "order_id": 17,
                "discord_message_id": 27,
                "client_id": 37,
                "status": "IN_PROGRESS",
                "client_name": "Тест",
                "optional_value": "дані",
            })
            return True

        with patch("order_lease_persistence.save_active_order_snapshot", save):
            result = await persist_active_order_snapshot(
                connection, order, owner_id=owner, generation=4
            )
        self.assertIsNone(result)

    async def test_false_fence_result_raises_without_legacy_fallback(self):
        async def save(*args, **kwargs):
            return False

        with patch("order_lease_persistence.save_active_order_snapshot", save):
            with self.assertRaises(OrderLeaseOwnershipLost):
                await persist_active_order_snapshot(
                    object(), FakeOrder(), owner_id=uuid4(), generation=1
                )

    async def test_rejects_non_dataclass(self):
        with self.assertRaises(TypeError):
            await persist_active_order_snapshot(
                object(), {"order_id": 1}, owner_id=uuid4(), generation=1
            )

    async def test_rejects_invalid_fence(self):
        with self.assertRaises(ValueError):
            await persist_active_order_snapshot(
                object(), FakeOrder(), owner_id=uuid4(), generation=0
            )

    async def test_rejects_non_json_snapshot(self):
        order = FakeOrder()
        order.client_name = object()
        with self.assertRaises(ValueError):
            await persist_active_order_snapshot(
                object(), order, owner_id=uuid4(), generation=1
            )

    async def test_rejects_terminal_status_through_fenced_primitive(self):
        order = FakeOrder(status="COMPLETED")
        async def save(*args, **kwargs):
            raise ValueError("only active order statuses may use a lease-fenced save")

        with patch("order_lease_persistence.save_active_order_snapshot", save):
            with self.assertRaisesRegex(ValueError, "only active order statuses"):
                await persist_active_order_snapshot(
                    object(), order, owner_id=uuid4(), generation=1
                )


if __name__ == "__main__":
    unittest.main()
