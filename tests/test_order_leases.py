import unittest
import uuid
from pathlib import Path

from order_leases import (
    claim_order_lease,
    finalize_order_lease,
    UnresolvedOrderOperations,
    release_order_lease,
    renew_order_lease,
    save_active_order_snapshot,
)


class FakeTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakeConnection:
    def __init__(self, result=None, unresolved=False):
        self.result = result
        self.unresolved = unresolved
        self.calls = []

    def transaction(self):
        return FakeTransaction()

    async def fetchval(self, query, *args):
        self.calls.append((query, args))
        normalized = " ".join(query.split()).upper()
        if normalized.startswith("SHOW TRANSACTION_ISOLATION"):
            return "read committed"
        if "SELECT EXISTS" in normalized and "GROX_ORDER_OPERATIONS" in normalized:
            return self.unresolved
        if "UPDATE PUBLIC.GROX_ORDERS" in normalized:
            return self.result
        return self.result

    async def fetchrow(self, query, *args):
        self.calls.append((query, args))
        return {"order_id": args[0]} if self.result is not None else None

class OrderLeaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.owner = uuid.uuid4()

    async def test_claim_is_one_atomic_update_and_returns_generation(self):
        connection = FakeConnection(4)
        generation = await claim_order_lease(
            connection, order_id=1040, owner_id=self.owner, lease_seconds=90
        )
        self.assertEqual(generation, 4)
        query, args = connection.calls[0]
        self.assertIn("UPDATE public.grox_orders", query)
        self.assertIn("lease_generation = lease_generation + 1", query)
        self.assertIn("lease_expires_at <= clock_timestamp()", query)
        self.assertIn("(lease_owner IS NULL AND lease_expires_at IS NULL)", query)
        self.assertIn("(lease_owner IS NOT NULL AND lease_expires_at <= clock_timestamp())", query)
        self.assertIn("RETURNING lease_generation", query)
        self.assertEqual(args, (1040, self.owner, 90))

    async def test_claim_returns_none_when_another_worker_owns_order(self):
        connection = FakeConnection(None)
        result = await claim_order_lease(
            connection, order_id=1040, owner_id=self.owner
        )
        self.assertIsNone(result)

    async def test_renew_requires_live_exact_owner_and_generation(self):
        connection = FakeConnection(1040)
        renewed = await renew_order_lease(
            connection, order_id=1040, owner_id=self.owner, generation=4
        )
        self.assertTrue(renewed)
        query, args = connection.calls[0]
        self.assertIn("lease_owner = $2", query)
        self.assertIn("lease_generation = $3", query)
        self.assertIn("lease_expires_at > clock_timestamp()", query)
        self.assertEqual(args, (1040, self.owner, 4, 90))

    async def test_expired_or_superseded_owner_cannot_renew(self):
        connection = FakeConnection(None)
        renewed = await renew_order_lease(
            connection, order_id=1040, owner_id=self.owner, generation=3
        )
        self.assertFalse(renewed)

    async def test_old_generation_cannot_release_successor_lease(self):
        connection = FakeConnection(None)
        released = await release_order_lease(
            connection, order_id=1040, owner_id=self.owner, generation=3
        )
        self.assertFalse(released)
        query, args = connection.calls[0]
        self.assertIn("lease_generation = $3", query)
        self.assertEqual(args, (1040, self.owner, 3))

    async def test_exact_owner_and_generation_can_release(self):
        connection = FakeConnection(1040)
        released = await release_order_lease(
            connection, order_id=1040, owner_id=self.owner, generation=4
        )
        self.assertTrue(released)
        self.assertIn("lease_owner = NULL", connection.calls[0][0])

    async def test_active_snapshot_is_fenced_by_owner_generation_and_expiry(self):
        connection = FakeConnection(1040)
        saved = await save_active_order_snapshot(
            connection,
            order_id=1040,
            discord_message_id=2001,
            client_id=3001,
            status="IN_PROGRESS",
            payload='{"status":"IN_PROGRESS"}',
            owner_id=self.owner,
            generation=4,
        )
        self.assertTrue(saved)
        query, args = connection.calls[0]
        self.assertIn("lease_owner = $6", query)
        self.assertIn("lease_generation = $7", query)
        self.assertIn("lease_expires_at > clock_timestamp()", query)
        self.assertEqual(args[-2:], (self.owner, 4))

    async def test_active_snapshot_fails_closed_after_lease_loss(self):
        connection = FakeConnection(None)
        saved = await save_active_order_snapshot(
            connection,
            order_id=1040,
            discord_message_id=2001,
            client_id=3001,
            status="IN_PROGRESS",
            payload='{"status":"IN_PROGRESS"}',
            owner_id=self.owner,
            generation=3,
        )
        self.assertFalse(saved)

    async def test_terminal_status_cannot_use_active_snapshot_helper(self):
        with self.assertRaisesRegex(ValueError, "only active"):
            await save_active_order_snapshot(
                FakeConnection(),
                order_id=1040,
                discord_message_id=2001,
                client_id=3001,
                status="COMPLETED",
                payload='{"status":"COMPLETED"}',
                owner_id=self.owner,
                generation=4,
            )

    async def test_invalid_lease_duration_is_rejected(self):
        with self.assertRaises(ValueError):
            await claim_order_lease(
                FakeConnection(), order_id=1040, owner_id=self.owner, lease_seconds=0
            )

    async def test_terminal_finalize_is_one_fenced_cas_and_clears_lease(self):
        connection = FakeConnection(1040)
        finalized = await finalize_order_lease(
            connection,
            order_id=1040,
            status="COMPLETED",
            payload='{"status":"COMPLETED"}',
            owner_id=self.owner,
            generation=4,
        )
        self.assertTrue(finalized)
        query, args = next(call for call in connection.calls if "UPDATE public.grox_orders" in call[0])
        self.assertIn("lease_owner = $4", query)
        self.assertIn("lease_generation = $5", query)
        self.assertIn("lease_expires_at > clock_timestamp()", query)
        self.assertIn("status IN ('WAITING_TZ', 'IN_PROGRESS')", query)
        self.assertIn("lease_owner = NULL", query)
        self.assertIn("lease_expires_at = NULL", query)
        self.assertEqual(args, (1040, "COMPLETED", '{"status":"COMPLETED"}', self.owner, 4))
        self.assertTrue(any("FOR UPDATE" in query for query, _ in connection.calls))
        self.assertTrue(any("GROX_ORDER_OPERATIONS" in query.upper() for query, _ in connection.calls))

    async def test_terminal_finalize_blocks_unresolved_provider_operations(self):
        connection = FakeConnection(1040, unresolved=True)
        with self.assertRaises(UnresolvedOrderOperations):
            await finalize_order_lease(
                connection,
                order_id=1040,
                status="COMPLETED",
                payload='{"status":"COMPLETED"}',
                owner_id=self.owner,
                generation=4,
            )
        self.assertFalse(any(
            "UPDATE PUBLIC.GROX_ORDERS" in query.upper()
            for query, _ in connection.calls
        ))
        self.assertTrue(any(
            "GROX_ORDER_OPERATIONS" in query.upper()
            for query, _ in connection.calls
        ))
    async def test_terminal_finalize_rejects_recovery_only_state(self):
        with self.assertRaisesRegex(ValueError, "terminal"):
            await finalize_order_lease(
                FakeConnection(),
                order_id=1040,
                status="DEPLOYMENT_RECOVERED",
                payload='{"status":"DEPLOYMENT_RECOVERED"}',
                owner_id=self.owner,
                generation=4,
            )

    async def test_stale_owner_cannot_finalize(self):
        connection = FakeConnection(None)
        finalized = await finalize_order_lease(
            connection,
            order_id=1040,
            status="ERROR",
            payload='{"status":"ERROR"}',
            owner_id=self.owner,
            generation=3,
        )
        self.assertFalse(finalized)

    def test_migration_adds_lease_columns_without_runtime_ddl(self):
        migration = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "2026-12-21-active-order-leases.sql"
        ).read_text(encoding="utf-8")
        self.assertIn("ADD COLUMN IF NOT EXISTS lease_owner UUID", migration)
        self.assertIn("lease_generation BIGINT NOT NULL DEFAULT 0", migration)
        self.assertIn("lease_expires_at TIMESTAMPTZ", migration)
        self.assertNotIn("GRANT CREATE", migration)


if __name__ == "__main__":
    unittest.main()
