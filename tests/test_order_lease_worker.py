import asyncio
import unittest
from unittest.mock import AsyncMock

from order_lease_worker import OrderLeaseWriter


class OrderLeaseWriterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.context = type("Context", (), {
            "save_active": AsyncMock(),
            "finalize": AsyncMock(),
            "release_pre_render_token_reservation": AsyncMock(return_value=True),
            "get_provider_operation": AsyncMock(return_value="operation"),
            "plan_provider_operation": AsyncMock(return_value="planned"),
            "authorize_provider_operation": AsyncMock(return_value="authorized"),
            "observe_provider_operation": AsyncMock(return_value="observed"),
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
        self.assertFalse(self.writer.finalization_attempted)
        await self.writer.save(order)
        self.assertTrue(self.writer.finalization_attempted)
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

    async def test_terminal_finalize_waits_for_in_flight_provider_operation(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def pause_plan(**operation):
            entered.set()
            await release.wait()
            return "planned"

        self.context.plan_provider_operation.side_effect = pause_plan
        operation_task = asyncio.create_task(
            self.writer.plan_provider_operation(
                order_id=41,
                operation_key="github_publish:project",
                provider="github",
                operation_kind="publish_repository",
                provider_identity={"repository": "owner/repo"},
                fingerprint_version="sha256-json-v1",
                request_fingerprint="sha256:abc",
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=2)
        terminal_task = asyncio.create_task(
            self.writer.save(type("Order", (), {"status": "COMPLETED"})())
        )
        await asyncio.sleep(0)
        self.context.finalize.assert_not_awaited()
        release.set()
        self.assertEqual(await asyncio.wait_for(operation_task, timeout=2), "planned")
        await asyncio.wait_for(terminal_task, timeout=2)
        self.context.finalize.assert_awaited_once()

    async def test_terminal_finalize_waits_for_in_flight_active_snapshot(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def pause_active(order):
            entered.set()
            await release.wait()

        self.context.save_active.side_effect = pause_active
        active_task = asyncio.create_task(
            self.writer.save(type("Order", (), {"status": "IN_PROGRESS"})())
        )
        await asyncio.wait_for(entered.wait(), timeout=2)
        terminal_task = asyncio.create_task(
            self.writer.save(type("Order", (), {"status": "COMPLETED"})())
        )
        await asyncio.sleep(0)
        self.context.finalize.assert_not_awaited()
        release.set()
        await asyncio.wait_for(active_task, timeout=2)
        await asyncio.wait_for(terminal_task, timeout=2)
        self.context.save_active.assert_awaited_once()
        self.context.finalize.assert_awaited_once()

    async def test_active_snapshot_is_rejected_while_terminal_finalize_is_in_flight(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def pause_finalize(order):
            entered.set()
            await release.wait()

        self.context.finalize.side_effect = pause_finalize
        terminal_task = asyncio.create_task(
            self.writer.save(type("Order", (), {"status": "COMPLETED"})())
        )
        await asyncio.wait_for(entered.wait(), timeout=2)
        with self.assertRaisesRegex(RuntimeError, "finalization has started"):
            await self.writer.save(type("Order", (), {"status": "IN_PROGRESS"})())
        self.context.save_active.assert_not_awaited()
        release.set()
        await asyncio.wait_for(terminal_task, timeout=2)
        self.context.finalize.assert_awaited_once()

    async def test_failed_finalize_is_not_marked_as_success(self):
        self.context.finalize.side_effect = RuntimeError("ambiguous commit")
        order = type("Order", (), {"status": "ERROR"})()
        self.assertFalse(self.writer.finalization_attempted)
        with self.assertRaisesRegex(RuntimeError, "ambiguous commit"):
            await self.writer.save(order)
        self.assertTrue(self.writer.finalization_attempted)
        self.assertIsNone(self.writer.terminal_status)
        with self.assertRaisesRegex(RuntimeError, "already attempted"):
            await self.writer.save(order)
        self.context.finalize.assert_awaited_once()

    async def test_unsupported_status_is_rejected_without_database_call(self):
        with self.assertRaisesRegex(ValueError, "unsupported order status"):
            await self.writer.save(type("Order", (), {"status": "DEPLOYING"})())
        self.context.save_active.assert_not_awaited()
        self.context.finalize.assert_not_awaited()

    async def test_provider_operation_read_delegates_with_matching_order(self):
        result = await self.writer.get_provider_operation(
            order_id=41, operation_key="github_publish:project"
        )
        self.assertEqual(result, "operation")
        self.context.get_provider_operation.assert_awaited_once_with(
            "github_publish:project"
        )

    async def test_provider_operation_read_rejects_order_mismatch(self):
        with self.assertRaisesRegex(ValueError, "does not match"):
            await self.writer.get_provider_operation(
                order_id=42, operation_key="github_publish:project"
            )
        self.context.get_provider_operation.assert_not_awaited()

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

    async def test_provider_operation_methods_delegate_with_matching_order(self):
        planned = await self.writer.plan_provider_operation(
            order_id=41,
            operation_key="github_publish:project",
            provider="github",
            operation_kind="publish_repository",
            provider_identity={"repository": "owner/repo"},
            fingerprint_version="sha256-json-v1",
            request_fingerprint="sha256:abc",
        )
        authorized = await self.writer.authorize_provider_operation(
            order_id=41, operation_key="github_publish:project"
        )
        observed = await self.writer.observe_provider_operation(
            order_id=41,
            operation_key="github_publish:project",
            expected_state="SUBMISSION_POSSIBLE",
            observation_state="CONFIRMED",
            evidence={"commit": "abc"},
        )
        self.assertEqual((planned, authorized, observed), ("planned", "authorized", "observed"))
        self.context.plan_provider_operation.assert_awaited_once()
        self.context.authorize_provider_operation.assert_awaited_once_with(
            operation_key="github_publish:project"
        )
        self.context.observe_provider_operation.assert_awaited_once_with(
            operation_key="github_publish:project",
            expected_state="SUBMISSION_POSSIBLE",
            observation_state="CONFIRMED",
            evidence={"commit": "abc"},
        )

    async def test_provider_operation_rejects_mismatched_order(self):
        with self.assertRaisesRegex(ValueError, "does not match"):
            await self.writer.authorize_provider_operation(
                order_id=42, operation_key="github_publish:project"
            )
        self.context.authorize_provider_operation.assert_not_awaited()

    async def test_provider_operation_is_blocked_after_finalization_attempt(self):
        self.context.finalize.side_effect = RuntimeError("ambiguous finalization")
        with self.assertRaisesRegex(RuntimeError, "ambiguous finalization"):
            await self.writer.save(type("Order", (), {"status": "ERROR"})())
        with self.assertRaisesRegex(RuntimeError, "blocked after finalization"):
            await self.writer.plan_provider_operation(
                order_id=41,
                operation_key="github_publish:project",
                provider="github",
                operation_kind="publish_repository",
                provider_identity={"repository": "owner/repo"},
                fingerprint_version="sha256-json-v1",
                request_fingerprint="sha256:abc",
            )
        self.context.plan_provider_operation.assert_not_awaited()

    async def test_context_is_required(self):
        with self.assertRaisesRegex(TypeError, "required"):
            OrderLeaseWriter(None)


if __name__ == "__main__":
    unittest.main()
