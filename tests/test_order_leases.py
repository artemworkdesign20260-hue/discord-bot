import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from order_leases import (
    claim_order_lease,
    claim_resumable_order_lease,
    finalize_order_lease,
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
    def __init__(self, result=None, *, lease_owner=None, lease_generation=4):
        self.result = result
        self.calls = []
        self.lease_owner = lease_owner
        self.lease_generation = lease_generation

    def transaction(self):
        return FakeTransaction()

    async def fetchrow(self, query, *args):
        self.calls.append((query, args))
        if "FROM public.grox_orders" in query and "FOR UPDATE" in query:
            if self.lease_owner is None:
                return None
            return {
                "lease_owner": self.lease_owner,
                "lease_generation": self.lease_generation,
                "lease_expires_at": datetime.now(timezone.utc) + timedelta(hours=1),
                "status": "WAITING_TZ",
            }
        return None

    async def fetchval(self, query, *args):
        self.calls.append((query, args))
        if "SELECT $1::timestamptz > clock_timestamp()" in query:
            return True
        if "SELECT EXISTS" in query and "grox_order_operations" in query:
            return False
        return self.result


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

    async def test_resumable_claim_can_require_exact_recovery_status(self):
        connection = FakeConnection(5)
        generation = await claim_resumable_order_lease(
            connection,
            order_id=1040,
            owner_id=self.owner,
            expected_status="DEPLOYMENT_RECOVERED",
        )
        self.assertEqual(generation, 5)
        query, args = connection.calls[0]
        self.assertIn("AND ($4::text IS NULL OR status = $4)", query)
        self.assertIn("status IN ('INTERRUPTED', 'IN_PROGRESS', 'DEPLOYMENT_RECOVERED')", query)
        self.assertEqual(args, (1040, self.owner, 90, "DEPLOYMENT_RECOVERED"))

    async def test_resumable_claim_rejects_unsupported_expected_status(self):
        with self.assertRaisesRegex(ValueError, "expected_status"):
            await claim_resumable_order_lease(
                FakeConnection(),
                order_id=1040,
                owner_id=self.owner,
                expected_status="COMPLETED",
            )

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

    async def test_terminal_finalize_checks_lease_and_unresolved_operations_transactionally(self):
        connection = FakeConnection(1040, lease_owner=self.owner)
        finalized = await finalize_order_lease(
            connection,
            order_id=1040,
            status="COMPLETED",
            payload='{"status":"COMPLETED"}',
            owner_id=self.owner,
            generation=4,
        )
        self.assertTrue(finalized)
        queries = [query for query, _ in connection.calls]
        self.assertTrue(any("FOR UPDATE" in query and "public.grox_orders" in query for query in queries))
        self.assertTrue(any("grox_order_operations" in query and "OUTCOME_UNKNOWN" in query for query in queries))
        update_query = next(query for query in queries if "UPDATE public.grox_orders" in query)
        self.assertIn("lease_owner = $4", update_query)
        self.assertIn("lease_generation = $5", update_query)
        self.assertIn("lease_expires_at > clock_timestamp()", update_query)
        self.assertIn("status IN ('WAITING_TZ', 'IN_PROGRESS')", update_query)
        self.assertIn("lease_owner = NULL", update_query)
        self.assertIn("lease_expires_at = NULL", update_query)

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
        connection = FakeConnection(
            1040, lease_owner=self.owner, lease_generation=4
        )
        finalized = await finalize_order_lease(
            connection,
            order_id=1040,
            status="ERROR",
            payload='{"status":"ERROR"}',
            owner_id=self.owner,
            generation=3,
        )
        self.assertFalse(finalized)
        self.assertFalse(any("UPDATE public.grox_orders" in query for query, _ in connection.calls))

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
