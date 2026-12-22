import unittest
from unittest.mock import AsyncMock

from order_lease_worker import OrderLeaseWriter


class OrderLeaseWriterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.context = type("Context", (), {
            "save_active": AsyncMock(),
            "finalize": AsyncMock(),
            "release_pre_render_token_reservation": AsyncMock(return_value=True),
            "order_id": 41,
        })()
        self.writer = OrderLeaseWriter(self.context)

    async def test_active_states_use_fenced_active_snapshot(self):
        for status in ("WAITING_TZ", "IN_PROGRESS"):
            order = type("Order", (), {"status": status})()
            await self.writer.save(order)
        self.assertEqual(self.context.save_active.await_count, 2)
        self.context.finalize.assert_not_awaited()

    async def test_terminal_state_uses_exactly_one_finalize(self):
        order = type("Order", (), {"status": "COMPLETED"})()
        await self.writer.save(order)
        await self.writer.save(order)
        self.context.finalize.assert_awaited_once_with(order)
        self.assertEqual(self.writer.terminal_status, "COMPLETED")

    async def test_terminal_status_cannot_be_changed_after_finalize(self):
        await self.writer.save(type("Order", (), {"status": "ERROR"})())
        with self.assertRaisesRegex(RuntimeError, "cannot change"):
            await self.writer.save(type("Order", (), {"status": "COMPLETED"})())
        self.context.finalize.assert_awaited_once()

    async def test_active_snapshot_is_rejected_after_finalize(self):
        await self.writer.save(type("Order", (), {"status": "EXPIRED"})())
        with self.assertRaisesRegex(RuntimeError, "after terminal"):
            await self.writer.save(type("Order", (), {"status": "IN_PROGRESS"})())
        self.context.save_active.assert_not_awaited()

    async def test_failed_finalize_is_not_marked_as_success(self):
        self.context.finalize.side_effect = RuntimeError("ambiguous commit")
        order = type("Order", (), {"status": "ERROR"})()
        with self.assertRaisesRegex(RuntimeError, "ambiguous commit"):
            await self.writer.save(order)
        self.assertIsNone(self.writer.terminal_status)
        with self.assertRaisesRegex(RuntimeError, "already attempted"):
            await self.writer.save(order)
        self.context.finalize.assert_awaited_once()

    async def test_unsupported_status_is_rejected_without_database_call(self):
        with self.assertRaisesRegex(ValueError, "unsupported order status"):
            await self.writer.save(type("Order", (), {"status": "DEPLOYING"})())
        self.context.save_active.assert_not_awaited()
        self.context.finalize.assert_not_awaited()

    async def test_pre_render_token_release_delegates_through_matching_order(self):
        released = await self.writer.release_pre_render_token_reservation(
            order_id=41, token_fingerprint="a" * 64
        )
        self.assertTrue(released)
        self.context.release_pre_render_token_reservation.assert_awaited_once_with(
            "a" * 64
        )

    async def test_pre_render_token_release_rejects_order_mismatch(self):
        with self.assertRaisesRegex(ValueError, "does not match"):
            await self.writer.release_pre_render_token_reservation(
                order_id=42, token_fingerprint="a" * 64
            )
        self.context.release_pre_render_token_reservation.assert_not_awaited()

    async def test_pre_render_token_release_is_blocked_after_finalization_attempt(self):
        self.context.finalize.side_effect = RuntimeError("ambiguous finalization")
        with self.assertRaisesRegex(RuntimeError, "ambiguous finalization"):
            await self.writer.save(type("Order", (), {"status": "ERROR"})())
        with self.assertRaisesRegex(RuntimeError, "after finalization"):
            await self.writer.release_pre_render_token_reservation(
                order_id=41, token_fingerprint="a" * 64
            )
        self.context.release_pre_render_token_reservation.assert_not_awaited()

    async def test_context_is_required(self):
        with self.assertRaisesRegex(TypeError, "required"):
            OrderLeaseWriter(None)


if __name__ == "__main__":
    unittest.main()
