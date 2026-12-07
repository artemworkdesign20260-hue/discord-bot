import unittest

from order_limits import reserve_order_slot, release_order_slot


class OrderSlotTests(unittest.TestCase):
    def setUp(self):
        self.active_orders = set()
        self.active_clients = {}

    def test_reserves_capacity_before_task_is_scheduled(self):
        self.assertEqual(
            reserve_order_slot(101, 7, self.active_orders, self.active_clients, 2),
            "reserved",
        )
        self.assertEqual(
            reserve_order_slot(102, 7, self.active_orders, self.active_clients, 2),
            "reserved",
        )
        self.assertEqual(self.active_clients[7], 2)

    def test_rejects_third_simultaneous_order_at_limit(self):
        reserve_order_slot(101, 7, self.active_orders, self.active_clients, 2)
        reserve_order_slot(102, 7, self.active_orders, self.active_clients, 2)
        self.assertEqual(
            reserve_order_slot(103, 7, self.active_orders, self.active_clients, 2),
            "limit",
        )
        self.assertNotIn(103, self.active_orders)

    def test_rejects_duplicate_message(self):
        reserve_order_slot(101, 7, self.active_orders, self.active_clients, 3)
        self.assertEqual(
            reserve_order_slot(101, 7, self.active_orders, self.active_clients, 3),
            "duplicate",
        )
        self.assertEqual(self.active_clients[7], 1)

    def test_limits_are_independent_per_client(self):
        reserve_order_slot(101, 7, self.active_orders, self.active_clients, 1)
        self.assertEqual(
            reserve_order_slot(102, 8, self.active_orders, self.active_clients, 1),
            "reserved",
        )

    def test_release_allows_next_order(self):
        reserve_order_slot(101, 7, self.active_orders, self.active_clients, 1)
        release_order_slot(101, 7, self.active_orders, self.active_clients)
        self.assertEqual(
            reserve_order_slot(102, 7, self.active_orders, self.active_clients, 1),
            "reserved",
        )

    def test_release_is_idempotent(self):
        reserve_order_slot(101, 7, self.active_orders, self.active_clients, 2)
        release_order_slot(101, 7, self.active_orders, self.active_clients)
        release_order_slot(101, 7, self.active_orders, self.active_clients)
        self.assertNotIn(101, self.active_orders)
        self.assertNotIn(7, self.active_clients)

    def test_duplicate_release_does_not_release_another_order(self):
        reserve_order_slot(101, 7, self.active_orders, self.active_clients, 2)
        reserve_order_slot(102, 7, self.active_orders, self.active_clients, 2)
        release_order_slot(101, 7, self.active_orders, self.active_clients)
        release_order_slot(101, 7, self.active_orders, self.active_clients)
        self.assertEqual(self.active_clients[7], 1)
        self.assertIn(102, self.active_orders)


if __name__ == "__main__":
    unittest.main()
