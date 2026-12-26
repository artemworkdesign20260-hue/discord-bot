import asyncio
import unittest
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from unittest.mock import AsyncMock, patch

import order_lease_context
from order_lease_context import OrderLeaseContext
from order_lease_persistence import (
    OrderLeaseFinalizationPreparationFailed,
    OrderLeaseFinalizationUncertain,
    OrderLeaseOwnershipLost,
    OrderLeasePersistenceUncertain,
)


@dataclass
class FakeOrder:
    order_id: int = 41
    discord_message_id: int = 501
    client_id: int = 601
    status: str = "IN_PROGRESS"
    task: str = "build a bot"


class FakeConnection:
    def __init__(self, *, in_transaction=False):
        self.in_transaction = in_transaction

    def is_in_transaction(self):
        return self.in_transaction


class FakePool:
    def __init__(self):
        self.connection = FakeConnection(in_transaction=True)
        self.acquisitions = 0

    @asynccontextmanager
    async def acquire(self):
        self.acquisitions += 1
        yield self.connection


class OrderLeaseContextTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pool = FakePool()
        self.owner = uuid.uuid4()

    async def test_claim_returns_context_with_database_generation(self):
        with patch.object(order_lease_context, "claim_order_lease", new=AsyncMock(return_value=7)) as claim:
            context = await OrderLeaseContext.claim(
                self.pool, order_id=41, owner_id=self.owner
            )
        self.assertIsInstance(context, OrderLeaseContext)
        self.assertEqual(context.generation, 7)
        claim.assert_awaited_once_with(
            self.pool.connection,
            order_id=41,
            owner_id=self.owner,
            lease_seconds=90,
        )

    async def test_claim_in_transaction_uses_existing_connection_without_pool_acquire(self):
        with patch.object(
            order_lease_context,
            "claim_order_lease",
            new=AsyncMock(return_value=13),
        ) as claim:
            context = await OrderLeaseContext.claim_in_transaction(
                self.pool,
                self.pool.connection,
                order_id=41,
                owner_id=self.owner,
            )
        self.assertIsInstance(context, OrderLeaseContext)
        self.assertEqual(context.generation, 13)
        self.assertEqual(self.pool.acquisitions, 0)
        claim.assert_awaited_once_with(
            self.pool.connection,
            order_id=41,
            owner_id=self.owner,
            lease_seconds=90,
        )

    async def test_claim_in_transaction_rejects_connection_without_active_transaction(self):
        connection = FakeConnection(in_transaction=False)
        with patch.object(
            order_lease_context,
            "claim_order_lease",
            new=AsyncMock(return_value=13),
        ) as claim:
            with self.assertRaisesRegex(RuntimeError, "requires an active caller-owned"):
                await OrderLeaseContext.claim_in_transaction(
                    self.pool,
                    connection,
                    order_id=41,
                    owner_id=self.owner,
                )
        claim.assert_not_awaited()
        self.assertEqual(self.pool.acquisitions, 0)

    async def test_claim_resumable_uses_atomic_recovery_claim(self):
        with patch.object(
            order_lease_context,
            "claim_resumable_order_lease",
            new=AsyncMock(return_value=11),
        ) as claim:
            context = await OrderLeaseContext.claim_resumable(
                self.pool, order_id=41, owner_id=self.owner
            )
        self.assertIsInstance(context, OrderLeaseContext)
        self.assertEqual(context.generation, 11)
        claim.assert_awaited_once_with(
            self.pool.connection,
            order_id=41,
            owner_id=self.owner,
            lease_seconds=90,
            expected_status=None,
        )

    async def test_claim_resumable_passes_exact_expected_status(self):
        with patch.object(
            order_lease_context,
            "claim_resumable_order_lease",
            new=AsyncMock(return_value=12),
        ) as claim:
            context = await OrderLeaseContext.claim_resumable(
                self.pool,
                order_id=41,
                owner_id=self.owner,
                expected_status="DEPLOYMENT_RECOVERED",
            )
        self.assertEqual(context.generation, 12)
        claim.assert_awaited_once_with(
            self.pool.connection,
            order_id=41,
            owner_id=self.owner,
            lease_seconds=90,
            expected_status="DEPLOYMENT_RECOVERED",
        )

    async def test_claim_conflict_returns_none_without_context(self):
        with patch.object(order_lease_context, "claim_order_lease", new=AsyncMock(return_value=None)):
            context = await OrderLeaseContext.claim(
                self.pool, order_id=41, owner_id=self.owner
            )
        self.assertIsNone(context)

    async def test_renew_uses_exact_owner_generation_and_ttl(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=9,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        with patch.object(order_lease_context, "renew_order_lease", new=AsyncMock(return_value=True)) as renew:
            self.assertTrue(await context.renew())
        renew.assert_awaited_once_with(
            self.pool.connection, order_id=41, owner_id=self.owner,
            generation=9, lease_seconds=90,
        )

    async def test_active_save_delegates_with_fencing_identity(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=3,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        context.start_heartbeat(worker)
        with patch.object(order_lease_context, "persist_active_order_snapshot", new=AsyncMock()) as save:
            await context.save_active(FakeOrder())
        save.assert_awaited_once_with(
            self.pool.connection, unittest.mock.ANY,
            owner_id=self.owner, generation=3,
        )
        await context.stop_heartbeat()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_active_save_rejects_order_id_mismatch_before_database(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=3,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        with self.assertRaises(ValueError):
            await context.save_active(FakeOrder(order_id=42))
        self.assertEqual(self.pool.acquisitions, 0)

    async def test_renew_is_neutral_during_orderly_finalization(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=3,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        context._finalization_started = True
        with patch.object(
            order_lease_context,
            "renew_order_lease",
            new=AsyncMock(),
        ) as renew:
            self.assertIs(await context.renew(), True)
        renew.assert_not_awaited()
        self.assertEqual(self.pool.acquisitions, 0)

    async def test_token_reservation_release_uses_exact_live_fence(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=8,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        context.start_heartbeat(worker)
        with patch.object(
            order_lease_context,
            "release_pre_render_token_reservation",
            new=AsyncMock(return_value=True),
        ) as release:
            result = await context.release_pre_render_token_reservation("a" * 64)
        self.assertTrue(result)
        release.assert_awaited_once_with(
            self.pool.connection,
            order_id=41,
            token_fingerprint="a" * 64,
            owner_id=self.owner,
            generation=8,
        )
        await context.stop_heartbeat()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_token_reservation_release_fails_closed_after_heartbeat_loss(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=8,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        context.start_heartbeat(worker)
        context._heartbeat._lost.set()
        with patch.object(
            order_lease_context,
            "release_pre_render_token_reservation",
            new=AsyncMock(return_value=True),
        ) as release:
            with self.assertRaises(OrderLeaseOwnershipLost):
                await context.release_pre_render_token_reservation("a" * 64)
        release.assert_not_awaited()
        await context.stop_heartbeat()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_token_reservation_database_error_becomes_ownership_uncertain(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=8,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        context.start_heartbeat(worker)
        with patch.object(
            order_lease_context,
            "release_pre_render_token_reservation",
            new=AsyncMock(side_effect=ConnectionError("database unavailable")),
        ):
            with self.assertRaisesRegex(
                OrderLeaseOwnershipLost, "could not verify lease ownership"
            ):
                await context.release_pre_render_token_reservation("a" * 64)
        await context.stop_heartbeat()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_provider_operation_methods_use_exact_live_fence(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=12,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        context.start_heartbeat(worker)
        plan_result = object()
        authorization = object()
        observation = object()
        with (
            patch.object(order_lease_context, "ensure_operation_planned", new=AsyncMock(return_value=plan_result)) as plan,
            patch.object(order_lease_context, "authorize_operation_submission", new=AsyncMock(return_value=authorization)) as authorize,
            patch.object(order_lease_context, "record_operation_observation", new=AsyncMock(return_value=observation)) as observe,
        ):
            planned = await context.plan_provider_operation(
                operation_key="github_publish:project",
                provider="github",
                operation_kind="publish_repository",
                provider_identity={"repository": "owner/repo"},
                fingerprint_version="sha256-json-v1",
                request_fingerprint="sha256:abc",
            )
            authorized = await context.authorize_provider_operation(
                operation_key="github_publish:project"
            )
            recorded = await context.observe_provider_operation(
                operation_key="github_publish:project",
                expected_state="SUBMISSION_POSSIBLE",
                observation_state="CONFIRMED",
                evidence={"commit": "abc"},
            )
        self.assertIs(planned, plan_result)
        self.assertIs(authorized, authorization)
        self.assertIs(recorded, observation)
        plan.assert_awaited_once_with(
            self.pool.connection,
            order_id=41,
            owner_id=self.owner,
            generation=12,
            operation_key="github_publish:project",
            provider="github",
            operation_kind="publish_repository",
            provider_identity={"repository": "owner/repo"},
            fingerprint_version="sha256-json-v1",
            request_fingerprint="sha256:abc",
        )
        authorize.assert_awaited_once_with(
            self.pool.connection,
            order_id=41,
            operation_key="github_publish:project",
            owner_id=self.owner,
            generation=12,
        )
        observe.assert_awaited_once_with(
            self.pool.connection,
            order_id=41,
            operation_key="github_publish:project",
            expected_state="SUBMISSION_POSSIBLE",
            observation_state="CONFIRMED",
            evidence={"commit": "abc"},
            owner_id=self.owner,
            generation=12,
        )
        await context.stop_heartbeat()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_provider_operation_fails_closed_after_heartbeat_loss(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=12,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        context.start_heartbeat(worker)
        context._heartbeat._lost.set()
        with patch.object(
            order_lease_context, "ensure_operation_planned", new=AsyncMock()
        ) as plan:
            with self.assertRaises(OrderLeaseOwnershipLost):
                await context.plan_provider_operation(
                    operation_key="github_publish:project",
                    provider="github",
                    operation_kind="publish_repository",
                    provider_identity={"repository": "owner/repo"},
                    fingerprint_version="sha256-json-v1",
                    request_fingerprint="sha256:abc",
                )
        plan.assert_not_awaited()
        await context.stop_heartbeat()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


    async def test_provider_observation_database_error_is_recoverable_not_lease_loss(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=12,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        context.start_heartbeat(worker)
        with patch.object(
            order_lease_context,
            "record_operation_observation",
            new=AsyncMock(side_effect=ConnectionError("database acknowledgement lost")),
        ) as observe:
            with self.assertRaises(OrderLeasePersistenceUncertain) as raised:
                await context.observe_provider_operation(
                    operation_key="discord_completion_notice:123",
                    expected_state="SUBMISSION_POSSIBLE",
                    observation_state="CONFIRMED",
                    evidence={"message_id": "987654321", "channel_id": "123"},
                )
        self.assertNotIsInstance(raised.exception, OrderLeaseOwnershipLost)
        observe.assert_awaited_once()
        await context.stop_heartbeat()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_provider_operation_read_uses_exact_live_fence(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=15,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        context.start_heartbeat(worker)
        operation = object()
        with patch.object(
            order_lease_context,
            "get_provider_operation",
            new=AsyncMock(return_value=operation),
        ) as get_operation:
            result = await context.get_provider_operation("github_publish:project")
        self.assertIs(result, operation)
        get_operation.assert_awaited_once_with(
            self.pool.connection,
            order_id=41,
            operation_key="github_publish:project",
            owner_id=self.owner,
            generation=15,
        )
        await context.stop_heartbeat()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_provider_operation_read_fails_closed_after_heartbeat_loss(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=15,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        context.start_heartbeat(worker)
        context._heartbeat._lost.set()
        with patch.object(
            order_lease_context,
            "get_provider_operation",
            new=AsyncMock(),
        ) as get_operation:
            with self.assertRaises(OrderLeaseOwnershipLost):
                await context.get_provider_operation("github_publish:project")
        get_operation.assert_not_awaited()
        await context.stop_heartbeat()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_finalize_stops_heartbeat_before_terminal_cas(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=3,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        context.start_heartbeat(worker)
        order = FakeOrder(status="COMPLETED")
        with patch.object(order_lease_context, "finalize_order_lease", new=AsyncMock(return_value=True)) as finalize:
            await context.finalize(order)
        finalize.assert_awaited_once()
        self.assertEqual(finalize.await_args.kwargs["status"], "COMPLETED")
        self.assertEqual(finalize.await_args.kwargs["owner_id"], self.owner)
        self.assertEqual(finalize.await_args.kwargs["generation"], 3)
        self.assertTrue(context._finalized)
        self.assertFalse(context._heartbeat_active)
        with self.assertRaisesRegex(RuntimeError, "finalized"):
            await context.save_active(FakeOrder())
        with self.assertRaisesRegex(RuntimeError, "already finalized"):
            await context.finalize(order)
        finalize.assert_awaited_once()
        self.assertFalse(worker.done())
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_concurrent_finalize_calls_issue_only_one_terminal_cas(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=3,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        context.start_heartbeat(worker)
        entered_cas = asyncio.Event()
        release_cas = asyncio.Event()

        async def blocked_finalize(*args, **kwargs):
            entered_cas.set()
            await release_cas.wait()
            return True

        order = FakeOrder(status="COMPLETED")
        with patch.object(
            order_lease_context,
            "finalize_order_lease",
            new=AsyncMock(side_effect=blocked_finalize),
        ) as finalize:
            first = asyncio.create_task(context.finalize(order))
            await asyncio.wait_for(entered_cas.wait(), timeout=1)
            with self.assertRaisesRegex(RuntimeError, "already finalized or finalizing"):
                await context.finalize(order)
            release_cas.set()
            await asyncio.wait_for(first, timeout=1)

        finalize.assert_awaited_once()
        self.assertTrue(context._finalized)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_cancelled_terminal_cas_cannot_be_retried(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=3,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        context.start_heartbeat(worker)
        entered_cas = asyncio.Event()
        never_finish = asyncio.Event()

        async def blocked_finalize(*args, **kwargs):
            entered_cas.set()
            await never_finish.wait()
            return True

        order = FakeOrder(status="ERROR")
        with patch.object(
            order_lease_context,
            "finalize_order_lease",
            new=AsyncMock(side_effect=blocked_finalize),
        ) as finalize:
            attempt = asyncio.create_task(context.finalize(order))
            await asyncio.wait_for(entered_cas.wait(), timeout=1)
            attempt.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await attempt
            with self.assertRaisesRegex(RuntimeError, "already finalized or finalizing"):
                await context.finalize(order)

        finalize.assert_awaited_once()
        self.assertTrue(context._finalization_started)
        self.assertFalse(context._finalized)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_finalize_waits_for_in_flight_active_snapshot(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=3,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        context.start_heartbeat(worker)
        save_entered = asyncio.Event()
        allow_save = asyncio.Event()
        operations = []

        async def blocked_save(*args, **kwargs):
            operations.append("active-save-start")
            save_entered.set()
            await allow_save.wait()
            operations.append("active-save-finish")

        async def terminal_finalize(*args, **kwargs):
            operations.append("terminal-finalize")
            return True

        order = FakeOrder(status="COMPLETED")
        with patch.object(
            order_lease_context,
            "persist_active_order_snapshot",
            new=AsyncMock(side_effect=blocked_save),
        ) as save, patch.object(
            order_lease_context,
            "finalize_order_lease",
            new=AsyncMock(side_effect=terminal_finalize),
        ) as finalize:
            active_write = asyncio.create_task(context.save_active(FakeOrder()))
            await asyncio.wait_for(save_entered.wait(), timeout=1)
            terminal_write = asyncio.create_task(context.finalize(order))
            for _ in range(100):
                if context._finalization_started:
                    break
                await asyncio.sleep(0)
            self.assertTrue(context._finalization_started)
            self.assertFalse(finalize.await_count)
            allow_save.set()
            await asyncio.wait_for(active_write, timeout=1)
            await asyncio.wait_for(terminal_write, timeout=1)

        save.assert_awaited_once()
        finalize.assert_awaited_once()
        self.assertEqual(
            operations,
            ["active-save-start", "active-save-finish", "terminal-finalize"],
        )
        self.assertTrue(context._finalized)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_finalize_does_not_wait_for_cancellation_resistant_renewal(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=3,
            lease_seconds=90, heartbeat_interval_seconds=0.005,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        renew_started = asyncio.Event()
        renew_cancelled = asyncio.Event()
        allow_renew_exit = asyncio.Event()
        renew_finished = asyncio.Event()

        async def blocked_renew():
            renew_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                renew_cancelled.set()
                await allow_renew_exit.wait()
                renew_finished.set()
                raise

        with patch.object(context, "renew", new=AsyncMock(side_effect=blocked_renew)):
            context.start_heartbeat(worker)
            await asyncio.wait_for(renew_started.wait(), timeout=1)
            with patch.object(
                order_lease_context,
                "finalize_order_lease",
                new=AsyncMock(return_value=True),
            ) as finalize:
                terminal_task = asyncio.create_task(
                    context.finalize(FakeOrder(status="COMPLETED"))
                )
                await asyncio.wait_for(renew_cancelled.wait(), timeout=1)
                # The terminal CAS must not wait for a renewal coroutine that
                # suppresses cancellation; the DB fence serializes both writes.
                await asyncio.wait_for(terminal_task, timeout=0.2)
                finalize.assert_awaited_once()
                self.assertTrue(context._finalized)
                self.assertFalse(context._heartbeat_active)
                self.assertFalse(worker.done())

                allow_renew_exit.set()
                await asyncio.wait_for(renew_finished.wait(), timeout=1)

        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_finalize_rejects_nonterminal_order(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=3,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        with self.assertRaisesRegex(
            OrderLeaseFinalizationPreparationFailed,
            "preflight failed",
        ) as raised:
            await context.finalize(FakeOrder(status="IN_PROGRESS"))
        self.assertIsInstance(raised.exception.__cause__, ValueError)
        self.assertFalse(context._finalization_started)
        self.assertEqual(self.pool.acquisitions, 0)

    async def test_rejected_terminal_cas_surfaces_ownership_lost(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=3,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        context.start_heartbeat(worker)
        with patch.object(order_lease_context, "finalize_order_lease", new=AsyncMock(return_value=False)) as finalize:
            with self.assertRaises(OrderLeaseOwnershipLost):
                await context.finalize(FakeOrder(status="ERROR"))
        self.assertFalse(context._finalized)
        self.assertTrue(context._finalization_started)
        with self.assertRaisesRegex(RuntimeError, "already finalized or finalizing"):
            await context.finalize(FakeOrder(status="ERROR"))
        finalize.assert_awaited_once()
        with self.assertRaisesRegex(RuntimeError, "finalized or finalizing"):
            await context.save_active(FakeOrder())
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_finalize_heartbeat_shutdown_failure_is_preparation_failure_and_not_retried(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=3,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        context.start_heartbeat(worker)
        with patch.object(
            context,
            "stop_heartbeat",
            new=AsyncMock(side_effect=RuntimeError("heartbeat shutdown failed")),
        ), patch.object(
            order_lease_context,
            "finalize_order_lease",
            new=AsyncMock(),
        ) as finalize:
            with self.assertRaisesRegex(
                OrderLeaseFinalizationPreparationFailed,
                "heartbeat shutdown failed",
            ) as raised:
                await context.finalize(FakeOrder(status="COMPLETED"))
            self.assertIsInstance(raised.exception.__cause__, RuntimeError)
            with self.assertRaisesRegex(RuntimeError, "already finalized or finalizing"):
                await context.finalize(FakeOrder(status="COMPLETED"))
        finalize.assert_not_awaited()
        self.assertEqual(self.pool.acquisitions, 0)
        self.assertTrue(context._finalization_started)
        self.assertFalse(context._finalized)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_finalize_snapshot_serialization_failure_is_not_database_uncertainty(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=3,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        context.start_heartbeat(worker)
        invalid_order = FakeOrder(status="COMPLETED", task=object())
        with patch.object(
            order_lease_context,
            "finalize_order_lease",
            new=AsyncMock(),
        ) as finalize:
            with self.assertRaisesRegex(
                OrderLeaseFinalizationPreparationFailed,
                "no database write was attempted",
            ) as raised:
                await context.finalize(invalid_order)
            self.assertIsInstance(raised.exception.__cause__, TypeError)
            with self.assertRaisesRegex(RuntimeError, "already finalized or finalizing"):
                await context.finalize(invalid_order)
        finalize.assert_not_awaited()
        self.assertEqual(self.pool.acquisitions, 0)
        self.assertTrue(context._finalization_started)
        self.assertFalse(context._finalized)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_finalize_database_error_is_not_retried(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=3,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        context.start_heartbeat(worker)
        with patch.object(order_lease_context, "finalize_order_lease", new=AsyncMock(side_effect=RuntimeError("connection lost after submit"))) as finalize:
            with self.assertRaisesRegex(OrderLeaseFinalizationUncertain, "finalization outcome is uncertain") as raised:
                await context.finalize(FakeOrder(status="ERROR"))
            self.assertIsInstance(raised.exception.__cause__, RuntimeError)
            with self.assertRaisesRegex(RuntimeError, "already finalized or finalizing"):
                await context.finalize(FakeOrder(status="ERROR"))
        finalize.assert_awaited_once()
        self.assertTrue(context._finalization_started)
        self.assertFalse(context._finalized)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_finalize_connection_acquire_error_is_uncertain_and_not_retried(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=3,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        context.start_heartbeat(worker)

        @asynccontextmanager
        async def failing_acquire():
            raise RuntimeError("pool acquisition failed")
            yield self.pool.connection

        self.pool.acquire = failing_acquire
        with patch.object(
            order_lease_context,
            "finalize_order_lease",
            new=AsyncMock(),
        ) as finalize:
            with self.assertRaisesRegex(
                OrderLeaseFinalizationUncertain,
                "finalization outcome is uncertain",
            ) as raised:
                await context.finalize(FakeOrder(status="COMPLETED"))
            self.assertIsInstance(raised.exception.__cause__, RuntimeError)
            with self.assertRaisesRegex(RuntimeError, "already finalized or finalizing"):
                await context.finalize(FakeOrder(status="COMPLETED"))
        finalize.assert_not_awaited()
        self.assertTrue(context._finalization_started)
        self.assertFalse(context._finalized)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_finalize_cancellation_is_not_wrapped_as_uncertain(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=3,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        context.start_heartbeat(worker)
        with patch.object(
            order_lease_context,
            "finalize_order_lease",
            new=AsyncMock(side_effect=asyncio.CancelledError()),
        ) as finalize:
            with self.assertRaises(asyncio.CancelledError):
                await context.finalize(FakeOrder(status="COMPLETED"))
        finalize.assert_awaited_once()
        self.assertTrue(context._finalization_started)
        self.assertFalse(context._finalized)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_finalize_preserves_explicit_ownership_lost(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=3,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        context.start_heartbeat(worker)
        ownership_error = OrderLeaseOwnershipLost("fence rejected")
        with patch.object(
            order_lease_context,
            "finalize_order_lease",
            new=AsyncMock(side_effect=ownership_error),
        ) as finalize:
            with self.assertRaises(OrderLeaseOwnershipLost) as raised:
                await context.finalize(FakeOrder(status="ERROR"))
        self.assertIs(raised.exception, ownership_error)
        finalize.assert_awaited_once()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_real_renewal_loss_cancels_worker_and_blocks_context_writes(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=3,
            lease_seconds=90, heartbeat_interval_seconds=0.005,
            renew_timeout_seconds=0.05,
        )
        worker = asyncio.create_task(asyncio.Event().wait())
        renew_called = asyncio.Event()
        async def rejected_renewal(*args, **kwargs):
            renew_called.set()
            return False

        with patch.object(
            order_lease_context,
            "renew_order_lease",
            new=AsyncMock(side_effect=rejected_renewal),
        ) as renew, patch.object(
            order_lease_context,
            "persist_active_order_snapshot",
            new=AsyncMock(),
        ) as save, patch.object(
            order_lease_context,
            "finalize_order_lease",
            new=AsyncMock(),
        ) as finalize:
            context.start_heartbeat(worker)
            await asyncio.wait_for(renew_called.wait(), timeout=1)
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(worker, timeout=1)

            self.assertTrue(context.lost)
            with self.assertRaises(OrderLeaseOwnershipLost):
                await context.save_active(FakeOrder())
            with self.assertRaises(OrderLeaseOwnershipLost):
                await context.finalize(FakeOrder(status="ERROR"))

            renew.assert_awaited_once()
            save.assert_not_awaited()
            finalize.assert_not_awaited()

        await context.stop_heartbeat()

    async def test_worker_that_suppresses_cancellation_still_cannot_write_after_lease_loss(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=3,
            lease_seconds=90, heartbeat_interval_seconds=0.005,
            renew_timeout_seconds=0.05,
        )
        cancellation_seen = asyncio.Event()
        allow_worker_exit = asyncio.Event()

        async def cancellation_resistant_worker():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # Model application code that catches cancellation and keeps
                # running. Cancellation alone is not a hard side-effect fence.
                cancellation_seen.set()
                await allow_worker_exit.wait()
                return "continued after cancellation"

        worker = asyncio.create_task(cancellation_resistant_worker())
        renew_called = asyncio.Event()

        async def rejected_renewal(*args, **kwargs):
            renew_called.set()
            return False

        try:
            with patch.object(
                order_lease_context,
                "renew_order_lease",
                new=AsyncMock(side_effect=rejected_renewal),
            ) as renew, patch.object(
                order_lease_context,
                "persist_active_order_snapshot",
                new=AsyncMock(),
            ) as save, patch.object(
                order_lease_context,
                "finalize_order_lease",
                new=AsyncMock(),
            ) as finalize:
                context.start_heartbeat(worker)
                await asyncio.wait_for(renew_called.wait(), timeout=1)
                await asyncio.wait_for(cancellation_seen.wait(), timeout=1)

                self.assertFalse(worker.done())
                self.assertTrue(context.lost)
                with self.assertRaises(OrderLeaseOwnershipLost):
                    await context.save_active(FakeOrder())
                with self.assertRaises(OrderLeaseOwnershipLost):
                    await context.finalize(FakeOrder(status="ERROR"))

                renew.assert_awaited_once()
                save.assert_not_awaited()
                finalize.assert_not_awaited()
        finally:
            await context.stop_heartbeat()
            allow_worker_exit.set()
            if not worker.done():
                await asyncio.wait_for(worker, timeout=1)

    async def test_lost_heartbeat_blocks_active_save(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=3,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        context.start_heartbeat(worker)
        # Drive the same fail-closed signal used by a false database renewal.
        context._heartbeat._lost.set()
        with self.assertRaises(OrderLeaseOwnershipLost):
            await context.save_active(FakeOrder())
        await context.stop_heartbeat()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_lost_heartbeat_prevents_terminal_cas(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=3,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        context.start_heartbeat(worker)
        context._heartbeat._lost.set()
        with patch.object(order_lease_context, "finalize_order_lease", new=AsyncMock()) as finalize:
            with self.assertRaises(OrderLeaseOwnershipLost):
                await context.finalize(FakeOrder(status="ERROR"))
        finalize.assert_not_awaited()
        self.assertEqual(self.pool.acquisitions, 0)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_active_save_propagates_database_ownership_conflict(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=3,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        context.start_heartbeat(worker)
        with patch.object(
            order_lease_context,
            "persist_active_order_snapshot",
            new=AsyncMock(side_effect=OrderLeaseOwnershipLost("stale fence")),
        ):
            with self.assertRaisesRegex(OrderLeaseOwnershipLost, "stale fence"):
                await context.save_active(FakeOrder())
        await context.stop_heartbeat()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_cancelled_heartbeat_stop_disables_active_writes(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=3,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        context.start_heartbeat(worker)

        with patch.object(
            context._heartbeat,
            "stop",
            new=AsyncMock(side_effect=asyncio.CancelledError),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await context.stop_heartbeat()

        self.assertFalse(context._heartbeat_active)
        with self.assertRaisesRegex(RuntimeError, "running heartbeat"):
            await context.save_active(FakeOrder())
        self.assertEqual(self.pool.acquisitions, 0)

        await context._heartbeat.stop()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_stopped_heartbeat_blocks_active_writes(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=3,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        worker = asyncio.create_task(asyncio.sleep(60))
        context.start_heartbeat(worker)
        await context.stop_heartbeat()
        with self.assertRaisesRegex(RuntimeError, "running heartbeat"):
            await context.save_active(FakeOrder())
        self.assertEqual(self.pool.acquisitions, 0)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_active_save_requires_heartbeat_to_be_started(self):
        context = OrderLeaseContext(
            self.pool, order_id=41, owner_id=self.owner, generation=3,
            lease_seconds=90, heartbeat_interval_seconds=25,
            renew_timeout_seconds=10,
        )
        with self.assertRaisesRegex(RuntimeError, "running heartbeat"):
            await context.save_active(FakeOrder())
        self.assertEqual(self.pool.acquisitions, 0)

    async def test_invalid_claim_configuration_does_not_acquire_database_lease(self):
        with self.assertRaises(ValueError):
            await OrderLeaseContext.claim(
                self.pool, order_id=41, owner_id=self.owner,
                lease_seconds=30, heartbeat_interval_seconds=25,
                renew_timeout_seconds=10,
            )
        self.assertEqual(self.pool.acquisitions, 0)

    async def test_heartbeat_timing_must_fit_inside_lease_ttl(self):
        with self.assertRaises(ValueError):
            OrderLeaseContext(
                self.pool, order_id=41, owner_id=self.owner, generation=3,
                lease_seconds=30, heartbeat_interval_seconds=25,
                renew_timeout_seconds=10,
            )

    async def test_invalid_fence_identity_is_rejected(self):
        with self.assertRaises(ValueError):
            OrderLeaseContext(
                self.pool, order_id=41, owner_id=self.owner, generation=0,
                lease_seconds=90, heartbeat_interval_seconds=25,
                renew_timeout_seconds=10,
            )


if __name__ == "__main__":
    unittest.main()
