"""Real PostgreSQL concurrency tests for fenced order leases.

Set GROX_TEST_DATABASE_URL to a disposable PostgreSQL database. The suite
creates only its own uniquely identified rows and never targets Neon.
"""
from __future__ import annotations

import asyncio
import os
import unittest
import uuid
import json
from dataclasses import dataclass
from pathlib import Path

try:
    import asyncpg
except ImportError:  # PostgreSQL integration dependency is optional for unit-test jobs.
    asyncpg = None

from order_lease_context import OrderLeaseContext
from order_operation_ledger import (
    OperationIdentityConflict,
    OperationLeaseLost,
    OperationOutcome,
    OperationStateConflict,
    authorize_operation_submission,
    ensure_operation_planned,
    get_provider_operation,
    record_operation_observation,
)
from order_snapshot_persistence import (
    LegacySnapshotWriteResult,
    persist_legacy_order_snapshot,
)
from order_leases import (
    claim_order_lease,
    claim_resumable_order_lease,
    prepare_order_for_resume,
    finalize_order_lease,
    release_order_lease,
    release_pre_render_token_reservation,
    reserve_pre_render_token_reservation,
    renew_order_lease,
    save_active_order_snapshot,
)


@dataclass
class LeaseTestOrder:
    order_id: int
    discord_message_id: int
    client_id: int
    status: str


DATABASE_URL = os.getenv("GROX_TEST_DATABASE_URL")
MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "2026-12-21-active-order-leases.sql"
).read_text(encoding="utf-8")
OPERATION_LEDGER_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "2026-12-22-order-operation-ledger.sql"
).read_text(encoding="utf-8")
TOKEN_RESERVATION_IDENTITY_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "2026-12-17-discord-application-identity.sql"
).read_text(encoding="utf-8")
TOKEN_RESERVATION_ORDER_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "2026-12-21-token-reservation-order-uniqueness.sql"
).read_text(encoding="utf-8")


@unittest.skipUnless(
    DATABASE_URL and asyncpg is not None,
    "GROX_TEST_DATABASE_URL and asyncpg are required for PostgreSQL integration tests",
)
class PostgreSQLOrderLeaseIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.connection = await asyncpg.connect(DATABASE_URL)
        await self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS public.grox_orders (
                order_id BIGINT PRIMARY KEY,
                discord_message_id BIGINT NOT NULL UNIQUE,
                client_id BIGINT NOT NULL,
                status TEXT NOT NULL,
                payload JSONB NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        # The production migration grants the Render runtime role explicit
        # privileges. Create the same role in this disposable PostgreSQL
        # database so the real migration (including its GRANT statements) is
        # exercised rather than silently testing a grant-free variant.
        runtime_role_exists = await self.connection.fetchval(
            "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'grox_runtime')"
        )
        if not runtime_role_exists:
            await self.connection.execute("CREATE ROLE grox_runtime NOLOGIN")
        await self.connection.execute(MIGRATION)
        await self.connection.execute(OPERATION_LEDGER_MIGRATION)
        await self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS public.grox_discord_token_reservations (
                token_fingerprint TEXT PRIMARY KEY,
                order_id BIGINT NOT NULL,
                reserved_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        # Exercise the actual owner-run identity and one-reservation-per-order
        # migrations; the runtime must never silently manufacture these indexes.
        await self.connection.execute(TOKEN_RESERVATION_IDENTITY_MIGRATION)
        await self.connection.execute(TOKEN_RESERVATION_ORDER_MIGRATION)
        self.order_id = uuid.uuid4().int % (2**60) + 10_000
        self.owner_a = uuid.uuid4()
        self.owner_b = uuid.uuid4()
        await self.connection.execute(
            """
            INSERT INTO public.grox_orders
                (order_id, discord_message_id, client_id, status, payload)
            VALUES ($1, $2, $3, 'WAITING_TZ', '{}'::jsonb)
            """,
            self.order_id,
            self.order_id + 1,
            self.order_id + 2,
        )

    async def asyncTearDown(self):
        if self.connection is not None:
            await self.connection.execute(
                "DELETE FROM public.grox_discord_token_reservations WHERE order_id = $1",
                self.order_id,
            )
            await self.connection.execute(
                "DELETE FROM public.grox_orders WHERE order_id = $1",
                self.order_id,
            )
            await self.connection.close()

    async def test_new_order_insert_and_first_lease_are_atomic_against_startup_recovery(self):
        order_id = uuid.uuid4().int % (2**60) + 2_000_000
        message_id = order_id + 1
        client_id = order_id + 2
        owner = uuid.uuid4()
        recovery = await asyncpg.connect(DATABASE_URL)
        try:
            async with self.connection.transaction():
                await self.connection.execute(
                    """
                    INSERT INTO public.grox_orders
                        (order_id, discord_message_id, client_id, status, payload)
                    VALUES ($1, $2, $3, 'WAITING_TZ', '{"status":"WAITING_TZ"}'::jsonb)
                    """,
                    order_id,
                    message_id,
                    client_id,
                )

                # A plain MVCC read from another connection must not see
                # the uncommitted insert. Do not issue UPDATE here: PostgreSQL
                # would wait on the creator's row lock while this test waits
                # for recovery, creating an application-level deadlock.
                visible_before_commit = await recovery.fetchval(
                    "SELECT COUNT(*) FROM public.grox_orders WHERE order_id = $1",
                    order_id,
                )
                self.assertEqual(visible_before_commit, 0)

                generation = await claim_order_lease(
                    self.connection,
                    order_id=order_id,
                    owner_id=owner,
                )
                self.assertEqual(generation, 1)

            # After the creator commits, startup recovery can see the row,
            # but its live lease must make the recovery UPDATE a no-op.
            recovered = await recovery.execute(
                """
                UPDATE public.grox_orders
                SET status = 'INTERRUPTED',
                    payload = jsonb_set(
                        payload, '{status}', to_jsonb('INTERRUPTED'::text), true
                    ),
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = clock_timestamp()
                WHERE order_id = $1
                  AND status IN ('WAITING_TZ', 'IN_PROGRESS')
                  AND (
                      (lease_owner IS NULL AND lease_expires_at IS NULL)
                      OR (
                          lease_owner IS NOT NULL
                          AND lease_expires_at <= clock_timestamp()
                      )
                  )
                """,
                order_id,
            )
            self.assertEqual(recovered, "UPDATE 0")

            row = await recovery.fetchrow(
                """
                SELECT status, lease_owner, lease_generation, lease_expires_at
                FROM public.grox_orders
                WHERE order_id = $1
                """,
                order_id,
            )
            self.assertEqual(row["status"], "WAITING_TZ")
            self.assertEqual(row["lease_owner"], owner)
            self.assertEqual(row["lease_generation"], 1)
            self.assertIsNotNone(row["lease_expires_at"])
        finally:
            await recovery.execute(
                "DELETE FROM public.grox_orders WHERE order_id = $1",
                order_id,
            )
            await recovery.close()

    async def test_startup_recovery_still_interrupts_a_committed_orphaned_order(self):
        order_id = uuid.uuid4().int % (2**60) + 3_000_000
        message_id = order_id + 1
        client_id = order_id + 2
        try:
            await self.connection.execute(
                """
                INSERT INTO public.grox_orders
                    (order_id, discord_message_id, client_id, status, payload)
                VALUES ($1, $2, $3, 'WAITING_TZ', '{"status":"WAITING_TZ"}'::jsonb)
                """,
                order_id,
                message_id,
                client_id,
            )
            result = await self.connection.fetchval(
                """
                UPDATE public.grox_orders
                SET status = 'INTERRUPTED',
                    payload = jsonb_set(
                        payload, '{status}', to_jsonb('INTERRUPTED'::text), true
                    ),
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = clock_timestamp()
                WHERE order_id = $1
                  AND status IN ('WAITING_TZ', 'IN_PROGRESS')
                  AND (
                      (lease_owner IS NULL AND lease_expires_at IS NULL)
                      OR (
                          lease_owner IS NOT NULL
                          AND lease_expires_at <= clock_timestamp()
                      )
                  )
                RETURNING order_id
                """,
                order_id,
            )
            self.assertEqual(result, order_id)
            row = await self.connection.fetchrow(
                "SELECT status, payload FROM public.grox_orders WHERE order_id = $1",
                order_id,
            )
            self.assertEqual(row["status"], "INTERRUPTED")
            self.assertEqual(json.loads(row["payload"])["status"], "INTERRUPTED")
        finally:
            await self.connection.execute(
                "DELETE FROM public.grox_orders WHERE order_id = $1",
                order_id,
            )

    async def test_token_reservation_unique_constraints_survive_concurrent_inserts(self):
        base = uuid.uuid4().int % (2**60) + 100_000
        bot_a = str(100_000_000_000_000_000 + uuid.uuid4().int % 900_000_000_000_000_000)
        bot_b = str(100_000_000_000_000_000 + uuid.uuid4().int % 900_000_000_000_000_000)
        bot_c = str(100_000_000_000_000_000 + uuid.uuid4().int % 900_000_000_000_000_000)
        bot_d = str(100_000_000_000_000_000 + uuid.uuid4().int % 900_000_000_000_000_000)
        bot_e = str(100_000_000_000_000_000 + uuid.uuid4().int % 900_000_000_000_000_000)
        bot_f = str(100_000_000_000_000_000 + uuid.uuid4().int % 900_000_000_000_000_000)
        fingerprint_a = __import__("hashlib").sha256(uuid.uuid4().bytes).hexdigest()
        fingerprint_b = __import__("hashlib").sha256(uuid.uuid4().bytes).hexdigest()
        fingerprint_c = __import__("hashlib").sha256(uuid.uuid4().bytes).hexdigest()
        fingerprint_d = __import__("hashlib").sha256(uuid.uuid4().bytes).hexdigest()
        fingerprint_e = __import__("hashlib").sha256(uuid.uuid4().bytes).hexdigest()
        fingerprint_f = __import__("hashlib").sha256(uuid.uuid4().bytes).hexdigest()
        order_ids = [base + index for index in range(1, 7)]

        async def insert_reservation(order_id, fingerprint, bot_id):
            connection = await asyncpg.connect(DATABASE_URL)
            try:
                return await connection.fetchval(
                    """
                    INSERT INTO public.grox_discord_token_reservations
                        (token_fingerprint, order_id, bot_id)
                    VALUES ($1, $2, $3)
                    ON CONFLICT DO NOTHING
                    RETURNING token_fingerprint
                    """,
                    fingerprint,
                    order_id,
                    bot_id,
                )
            finally:
                await connection.close()

        try:
            # Same token across orders: the fingerprint primary key admits one.
            same_token = await asyncio.gather(
                insert_reservation(order_ids[0], fingerprint_a, bot_a),
                insert_reservation(order_ids[1], fingerprint_a, bot_b),
            )
            self.assertEqual(sum(value is not None for value in same_token), 1)

            # Different tokens for one order: the migration-created index admits one.
            same_order = await asyncio.gather(
                insert_reservation(order_ids[2], fingerprint_b, bot_d),
                insert_reservation(order_ids[2], fingerprint_c, bot_e),
            )
            self.assertEqual(sum(value is not None for value in same_order), 1)

            # Different orders for one Discord application: the identity index admits one.
            same_bot = await asyncio.gather(
                insert_reservation(order_ids[4], fingerprint_d, bot_f),
                insert_reservation(order_ids[5], fingerprint_e, bot_f),
            )
            self.assertEqual(sum(value is not None for value in same_bot), 1)
        finally:
            await self.connection.execute(
                "DELETE FROM public.grox_discord_token_reservations WHERE order_id = ANY($1::bigint[])",
                order_ids,
            )

    async def test_operation_ledger_migration_grants_least_privilege_runtime_access(self):
        self.assertTrue(await self.connection.fetchval(
            "SELECT has_table_privilege('grox_runtime', 'public.grox_order_operations', 'SELECT')"
        ))
        self.assertTrue(await self.connection.fetchval(
            "SELECT has_table_privilege('grox_runtime', 'public.grox_order_operations', 'INSERT')"
        ))
        self.assertTrue(await self.connection.fetchval(
            "SELECT has_table_privilege('grox_runtime', 'public.grox_order_operations', 'UPDATE')"
        ))
        self.assertFalse(await self.connection.fetchval(
            "SELECT has_table_privilege('grox_runtime', 'public.grox_order_operations', 'DELETE')"
        ))
        self.assertTrue(await self.connection.fetchval(
            "SELECT has_table_privilege('grox_runtime', 'public.grox_order_operation_attempts', 'INSERT')"
        ))
        self.assertFalse(await self.connection.fetchval(
            "SELECT has_table_privilege('grox_runtime', 'public.grox_order_operation_attempts', 'UPDATE')"
        ))
        self.assertFalse(await self.connection.fetchval(
            "SELECT has_table_privilege('grox_runtime', 'public.grox_order_operation_attempts', 'DELETE')"
        ))
        self.assertTrue(await self.connection.fetchval(
            "SELECT has_table_privilege('grox_runtime', 'public.grox_order_operation_observations', 'INSERT')"
        ))
        self.assertFalse(await self.connection.fetchval(
            "SELECT has_table_privilege('grox_runtime', 'public.grox_order_operation_observations', 'UPDATE')"
        ))
        self.assertFalse(await self.connection.fetchval(
            "SELECT has_table_privilege('grox_runtime', 'public.grox_order_operation_observations', 'DELETE')"
        ))

    async def test_operation_ledger_rejects_submission_metadata_on_planned_insert(self):
        with self.assertRaises(asyncpg.CheckViolationError):
            await self.connection.execute(
                """
                INSERT INTO public.grox_order_operations (
                    operation_id, order_id, operation_key, provider,
                    operation_kind, state, provider_identity,
                    fingerprint_version, request_fingerprint,
                    last_owner_generation, attempt_count, submission_possible_at
                )
                VALUES (
                    $1, $2, $3, 'github', 'workflow_dispatch', 'PLANNED',
                    '{}'::jsonb, 'sha256-json-v1', 'sha256:invalid-planned-state',
                    1, 1, NOW()
                )
                """,
                uuid.uuid4(),
                self.order_id,
                f"invalid-planned:{uuid.uuid4()}",
            )

    async def test_operation_ledger_installs_startup_required_planned_state_constraint(self):
        valid = await self.connection.fetchval(
            """
            SELECT EXISTS (
                SELECT 1
                FROM pg_catalog.pg_constraint
                WHERE conrelid = 'public.grox_order_operations'::regclass
                  AND conname = 'grox_order_operations_state_attempt_consistency'
                  AND contype = 'c'
                  AND pg_get_constraintdef(oid) ILIKE '%state = ''PLANNED''%'
                  AND pg_get_constraintdef(oid) ILIKE '%attempt_count = 0%'
                  AND pg_get_constraintdef(oid) ILIKE '%submission_possible_at IS NULL%'
            )
            """
        )
        self.assertTrue(valid)

    async def test_resumable_order_status_and_lease_are_claimed_atomically(self):
        second = await asyncpg.connect(DATABASE_URL)
        try:
            await self.connection.execute(
                "UPDATE public.grox_orders SET status = 'DEPLOYMENT_RECOVERED' WHERE order_id = $1",
                self.order_id,
            )

            results = await asyncio.gather(
                claim_resumable_order_lease(
                    self.connection,
                    order_id=self.order_id,
                    owner_id=self.owner_a,
                ),
                claim_resumable_order_lease(
                    second,
                    order_id=self.order_id,
                    owner_id=self.owner_b,
                ),
            )
            winners = [index for index, generation in enumerate(results) if generation is not None]
            self.assertEqual(len(winners), 1)
            self.assertEqual(results[winners[0]], 1)

            row = await self.connection.fetchrow(
                """
                SELECT status, lease_owner, lease_generation, lease_expires_at
                FROM public.grox_orders
                WHERE order_id = $1
                """,
                self.order_id,
            )
            expected_owner = (self.owner_a, self.owner_b)[winners[0]]
            self.assertEqual(row["status"], "IN_PROGRESS")
            self.assertEqual(row["lease_owner"], expected_owner)
            self.assertEqual(row["lease_generation"], 1)
            self.assertIsNotNone(row["lease_expires_at"])
        finally:
            await second.close()


    async def test_recovery_claim_cannot_take_over_changed_in_progress_order(self):
        await self.connection.execute(
            """
            UPDATE public.grox_orders
            SET status = 'IN_PROGRESS',
                lease_owner = $2,
                lease_generation = 3,
                lease_expires_at = NOW() - INTERVAL '1 second'
            WHERE order_id = $1
            """,
            self.order_id,
            self.owner_a,
        )
        generation = await claim_resumable_order_lease(
            self.connection,
            order_id=self.order_id,
            owner_id=self.owner_b,
            expected_status="DEPLOYMENT_RECOVERED",
        )
        self.assertIsNone(generation)
        row = await self.connection.fetchrow(
            """
            SELECT status, lease_owner, lease_generation, lease_expires_at
            FROM public.grox_orders
            WHERE order_id = $1
            """,
            self.order_id,
        )
        self.assertEqual(row["status"], "IN_PROGRESS")
        self.assertEqual(row["lease_owner"], self.owner_a)
        self.assertEqual(row["lease_generation"], 3)

    async def test_stale_owner_cannot_overwrite_active_snapshot_after_takeover(self):
        generation_a = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        initial_saved = await save_active_order_snapshot(
            self.connection,
            order_id=self.order_id,
            discord_message_id=self.order_id + 1,
            client_id=self.order_id + 2,
            status="IN_PROGRESS",
            payload='{"writer":"owner-a-initial"}',
            owner_id=self.owner_a,
            generation=generation_a,
        )
        self.assertTrue(initial_saved)

        await self.connection.execute(
            "UPDATE public.grox_orders SET lease_expires_at = NOW() - INTERVAL '1 second' WHERE order_id=$1",
            self.order_id,
        )
        generation_b = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_b
        )
        self.assertEqual(generation_b, generation_a + 1)

        stale_saved = await save_active_order_snapshot(
            self.connection,
            order_id=self.order_id,
            discord_message_id=self.order_id + 1,
            client_id=self.order_id + 2,
            status="IN_PROGRESS",
            payload='{"writer":"stale-owner-a"}',
            owner_id=self.owner_a,
            generation=generation_a,
        )
        row_after_stale_write = await self.connection.fetchrow(
            "SELECT status, payload, lease_owner, lease_generation FROM public.grox_orders WHERE order_id=$1",
            self.order_id,
        )
        self.assertFalse(stale_saved)
        self.assertEqual(row_after_stale_write["status"], "IN_PROGRESS")
        self.assertEqual(json.loads(row_after_stale_write["payload"]), {"writer": "owner-a-initial"})
        self.assertEqual(row_after_stale_write["lease_owner"], self.owner_b)
        self.assertEqual(row_after_stale_write["lease_generation"], generation_b)

        successor_saved = await save_active_order_snapshot(
            self.connection,
            order_id=self.order_id,
            discord_message_id=self.order_id + 1,
            client_id=self.order_id + 2,
            status="IN_PROGRESS",
            payload='{"writer":"owner-b"}',
            owner_id=self.owner_b,
            generation=generation_b,
        )
        final_payload = await self.connection.fetchval(
            "SELECT payload FROM public.grox_orders WHERE order_id=$1",
            self.order_id,
        )
        self.assertTrue(successor_saved)
        self.assertEqual(json.loads(final_payload), {"writer": "owner-b"})

    async def test_live_lease_owner_can_reserve_and_reuse_exact_token_identity(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        fingerprint = "d" * 64
        bot_id = "123456789012345681"

        reserved = await reserve_pre_render_token_reservation(
            self.connection,
            order_id=self.order_id,
            token_fingerprint=fingerprint,
            bot_id=bot_id,
            owner_id=self.owner_a,
            generation=generation,
        )
        repeated = await reserve_pre_render_token_reservation(
            self.connection,
            order_id=self.order_id,
            token_fingerprint=fingerprint,
            bot_id=bot_id,
            owner_id=self.owner_a,
            generation=generation,
        )
        changed_identity = await reserve_pre_render_token_reservation(
            self.connection,
            order_id=self.order_id,
            token_fingerprint="e" * 64,
            bot_id="123456789012345682",
            owner_id=self.owner_a,
            generation=generation,
        )

        self.assertTrue(reserved)
        self.assertTrue(repeated)
        self.assertFalse(changed_identity)

    async def test_stale_owner_cannot_create_token_reservation_after_takeover(self):
        generation_a = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        await self.connection.execute(
            "UPDATE public.grox_orders SET lease_expires_at = NOW() - INTERVAL '1 second' WHERE order_id=$1",
            self.order_id,
        )
        generation_b = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_b
        )
        self.assertEqual(generation_b, generation_a + 1)

        stale_result = await reserve_pre_render_token_reservation(
            self.connection,
            order_id=self.order_id,
            token_fingerprint="f" * 64,
            bot_id="123456789012345683",
            owner_id=self.owner_a,
            generation=generation_a,
        )
        retained = await self.connection.fetchval(
            "SELECT token_fingerprint FROM public.grox_discord_token_reservations WHERE order_id=$1",
            self.order_id,
        )
        successor_result = await reserve_pre_render_token_reservation(
            self.connection,
            order_id=self.order_id,
            token_fingerprint="0" * 64,
            bot_id="123456789012345684",
            owner_id=self.owner_b,
            generation=generation_b,
        )

        self.assertIsNone(stale_result)
        self.assertIsNone(retained)
        self.assertTrue(successor_result)

    async def test_live_lease_owner_can_release_pre_render_token_reservation(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        fingerprint = "a" * 64
        await self.connection.execute(
            """
            INSERT INTO public.grox_discord_token_reservations
                (token_fingerprint, order_id, bot_id)
            VALUES ($1, $2, $3)
            """,
            fingerprint, self.order_id, "123456789012345678",
        )

        released = await release_pre_render_token_reservation(
            self.connection,
            order_id=self.order_id,
            token_fingerprint=fingerprint,
            owner_id=self.owner_a,
            generation=generation,
        )

        self.assertTrue(released)
        remaining = await self.connection.fetchval(
            "SELECT token_fingerprint FROM public.grox_discord_token_reservations WHERE order_id=$1",
            self.order_id,
        )
        self.assertIsNone(remaining)

    async def test_stale_owner_cannot_release_token_after_successor_takeover(self):
        generation_a = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        fingerprint = "b" * 64
        await self.connection.execute(
            """
            INSERT INTO public.grox_discord_token_reservations
                (token_fingerprint, order_id, bot_id)
            VALUES ($1, $2, $3)
            """,
            fingerprint, self.order_id, "123456789012345679",
        )
        await self.connection.execute(
            "UPDATE public.grox_orders SET lease_expires_at = NOW() - INTERVAL '1 second' WHERE order_id=$1",
            self.order_id,
        )
        generation_b = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_b
        )
        self.assertEqual(generation_b, generation_a + 1)

        stale_release = await release_pre_render_token_reservation(
            self.connection,
            order_id=self.order_id,
            token_fingerprint=fingerprint,
            owner_id=self.owner_a,
            generation=generation_a,
        )
        self.assertIsNone(stale_release)
        retained = await self.connection.fetchval(
            "SELECT token_fingerprint FROM public.grox_discord_token_reservations WHERE order_id=$1",
            self.order_id,
        )
        self.assertEqual(retained, fingerprint)

        successor_release = await release_pre_render_token_reservation(
            self.connection,
            order_id=self.order_id,
            token_fingerprint=fingerprint,
            owner_id=self.owner_b,
            generation=generation_b,
        )
        self.assertTrue(successor_release)

    async def test_expired_lease_cannot_release_token_reservation(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        fingerprint = "c" * 64
        await self.connection.execute(
            """
            INSERT INTO public.grox_discord_token_reservations
                (token_fingerprint, order_id, bot_id)
            VALUES ($1, $2, $3)
            """,
            fingerprint, self.order_id, "123456789012345680",
        )
        await self.connection.execute(
            "UPDATE public.grox_orders SET lease_expires_at = NOW() - INTERVAL '1 second' WHERE order_id=$1",
            self.order_id,
        )

        released = await release_pre_render_token_reservation(
            self.connection,
            order_id=self.order_id,
            token_fingerprint=fingerprint,
            owner_id=self.owner_a,
            generation=generation,
        )

        self.assertIsNone(released)
        retained = await self.connection.fetchval(
            "SELECT token_fingerprint FROM public.grox_discord_token_reservations WHERE order_id=$1",
            self.order_id,
        )
        self.assertEqual(retained, fingerprint)

    async def test_legacy_save_order_upsert_reports_zero_row_guard_rejection(self):
        # Exercise the exact persistence adapter imported by main.save_order(),
        # not a copied SQL statement.
        order_id = self.order_id + 10
        discord_message_id = order_id + 1
        client_id = order_id + 2
        try:
            inserted = await persist_legacy_order_snapshot(
                self.connection,
                order_id=order_id,
                discord_message_id=discord_message_id,
                client_id=client_id,
                status="WAITING_TZ",
                payload='{"version":1}',
            )
            self.assertIs(inserted, LegacySnapshotWriteResult.INSERTED_OR_UPDATED)

            updated = await persist_legacy_order_snapshot(
                self.connection,
                order_id=order_id,
                discord_message_id=discord_message_id,
                client_id=client_id,
                status="IN_PROGRESS",
                payload='{"version":2}',
            )
            self.assertIs(updated, LegacySnapshotWriteResult.INSERTED_OR_UPDATED)
            row = await self.connection.fetchrow(
                "SELECT status, payload FROM grox_orders WHERE order_id=$1",
                order_id,
            )
            self.assertEqual(row["status"], "IN_PROGRESS")
            self.assertEqual(json.loads(row["payload"]), {"version": 2})

            await self.connection.execute(
                "UPDATE grox_orders SET status='COMPLETED' WHERE order_id=$1",
                order_id,
            )
            rejected = await persist_legacy_order_snapshot(
                self.connection,
                order_id=order_id,
                discord_message_id=discord_message_id,
                client_id=client_id,
                status="IN_PROGRESS",
                payload='{"version":3}',
            )
            self.assertIs(
                rejected,
                LegacySnapshotWriteResult.TERMINAL_GUARD_REJECTED,
            )
            row = await self.connection.fetchrow(
                "SELECT status, payload FROM grox_orders WHERE order_id=$1",
                order_id,
            )
            self.assertEqual(row["status"], "COMPLETED")
            self.assertEqual(json.loads(row["payload"]), {"version": 2})
        finally:
            await self.connection.execute(
                "DELETE FROM grox_orders WHERE order_id=$1", order_id
            )

    async def test_two_connections_racing_claim_exactly_one_lease(self):
        second = await asyncpg.connect(DATABASE_URL)
        try:
            results = await asyncio.gather(
                claim_order_lease(
                    self.connection, order_id=self.order_id, owner_id=self.owner_a
                ),
                claim_order_lease(
                    second, order_id=self.order_id, owner_id=self.owner_b
                ),
            )
            self.assertEqual(sum(value is not None for value in results), 1)
            self.assertEqual(sorted(value for value in results if value is not None), [1])
            row = await self.connection.fetchrow(
                "SELECT lease_owner, lease_generation FROM public.grox_orders WHERE order_id=$1",
                self.order_id,
            )
            self.assertIn(row["lease_owner"], (self.owner_a, self.owner_b))
            self.assertEqual(row["lease_generation"], 1)
        finally:
            await second.close()

    async def test_migration_is_idempotent_and_preserves_existing_generation(self):
        await self.connection.execute(
            "UPDATE public.grox_orders SET lease_generation = 7 WHERE order_id = $1",
            self.order_id,
        )
        await self.connection.execute(MIGRATION)

        columns = await self.connection.fetch(
            """
            SELECT column_name, data_type, is_nullable, column_default
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = 'grox_orders'
              AND column_name IN (
                  'lease_owner', 'lease_generation', 'lease_expires_at'
              )
            """
        )
        metadata = {row["column_name"]: row for row in columns}
        self.assertEqual(set(metadata), {
            "lease_owner", "lease_generation", "lease_expires_at"
        })
        self.assertEqual(metadata["lease_owner"]["data_type"], "uuid")
        self.assertEqual(metadata["lease_owner"]["is_nullable"], "YES")
        self.assertEqual(metadata["lease_generation"]["data_type"], "bigint")
        self.assertEqual(metadata["lease_generation"]["is_nullable"], "NO")
        self.assertIn("0", metadata["lease_generation"]["column_default"])
        self.assertEqual(
            metadata["lease_expires_at"]["data_type"],
            "timestamp with time zone",
        )
        self.assertEqual(metadata["lease_expires_at"]["is_nullable"], "YES")

        row = await self.connection.fetchrow(
            "SELECT lease_generation FROM public.grox_orders WHERE order_id = $1",
            self.order_id,
        )
        self.assertEqual(row["lease_generation"], 7)

    async def test_disconnected_worker_requires_expiry_before_successor_claim(self):
        worker_connection = await asyncpg.connect(DATABASE_URL)
        try:
            first_generation = await claim_order_lease(
                worker_connection,
                order_id=self.order_id,
                owner_id=self.owner_a,
            )
        finally:
            # Simulate an abrupt worker/process disconnect. PostgreSQL keeps
            # the durable lease; closing the connection must not release it.
            await worker_connection.close()

        self.assertEqual(first_generation, 1)
        blocked = await claim_order_lease(
            self.connection,
            order_id=self.order_id,
            owner_id=self.owner_b,
        )
        self.assertIsNone(blocked)

        await self.connection.execute(
            """
            UPDATE public.grox_orders
            SET lease_expires_at = NOW() - INTERVAL '1 second'
            WHERE order_id = $1
            """,
            self.order_id,
        )
        successor_generation = await claim_order_lease(
            self.connection,
            order_id=self.order_id,
            owner_id=self.owner_b,
        )
        self.assertEqual(successor_generation, 2)
        row = await self.connection.fetchrow(
            """
            SELECT lease_owner, lease_generation
            FROM public.grox_orders
            WHERE order_id = $1
            """,
            self.order_id,
        )
        self.assertEqual(row["lease_owner"], self.owner_b)
        self.assertEqual(row["lease_generation"], 2)

    async def test_live_lease_blocks_second_owner(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        blocked = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_b
        )
        self.assertEqual(generation, 1)
        self.assertIsNone(blocked)

    async def test_expired_lease_takeover_fences_old_owner(self):
        first_generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        await self.connection.execute(
            "UPDATE public.grox_orders SET lease_expires_at = NOW() - INTERVAL '1 second' WHERE order_id=$1",
            self.order_id,
        )
        second_generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_b
        )
        self.assertEqual((first_generation, second_generation), (1, 2))

        self.assertFalse(
            await renew_order_lease(
                self.connection,
                order_id=self.order_id,
                owner_id=self.owner_a,
                generation=first_generation,
            )
        )
        self.assertFalse(
            await release_order_lease(
                self.connection,
                order_id=self.order_id,
                owner_id=self.owner_a,
                generation=first_generation,
            )
        )
        self.assertFalse(
            await save_active_order_snapshot(
                self.connection,
                order_id=self.order_id,
                discord_message_id=self.order_id + 1,
                client_id=self.order_id + 2,
                status="IN_PROGRESS",
                payload='{"stale":true}',
                owner_id=self.owner_a,
                generation=first_generation,
            )
        )

        self.assertTrue(
            await renew_order_lease(
                self.connection,
                order_id=self.order_id,
                owner_id=self.owner_b,
                generation=second_generation,
            )
        )
        self.assertTrue(
            await save_active_order_snapshot(
                self.connection,
                order_id=self.order_id,
                discord_message_id=self.order_id + 1,
                client_id=self.order_id + 2,
                status="IN_PROGRESS",
                payload='{"current":true}',
                owner_id=self.owner_b,
                generation=second_generation,
            )
        )
        row = await self.connection.fetchrow(
            "SELECT status, payload, lease_owner, lease_generation FROM public.grox_orders WHERE order_id=$1",
            self.order_id,
        )
        self.assertEqual(row["status"], "IN_PROGRESS")
        self.assertEqual(json.loads(row["payload"]), {"current": True})
        self.assertEqual(row["lease_owner"], self.owner_b)
        self.assertEqual(row["lease_generation"], 2)

    async def test_expired_owner_cannot_release_before_successor_claim(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        self.assertEqual(generation, 1)
        await self.connection.execute(
            "UPDATE public.grox_orders SET lease_expires_at=NOW()-INTERVAL '1 second' WHERE order_id=$1",
            self.order_id,
        )

        released = await release_order_lease(
            self.connection,
            order_id=self.order_id,
            owner_id=self.owner_a,
            generation=generation,
        )
        self.assertFalse(released)
        row = await self.connection.fetchrow(
            "SELECT lease_owner, lease_generation FROM public.grox_orders WHERE order_id=$1",
            self.order_id,
        )
        self.assertEqual(row["lease_owner"], self.owner_a)
        self.assertEqual(row["lease_generation"], generation)

        successor_generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_b
        )
        self.assertEqual(successor_generation, 2)

    async def test_negative_generation_fails_closed_without_mutation(self):
        await self.connection.execute(
            """
            UPDATE public.grox_orders
            SET lease_generation = -1, lease_owner = NULL, lease_expires_at = NULL
            WHERE order_id = $1
            """,
            self.order_id,
        )
        result = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_b
        )
        self.assertIsNone(result)
        row = await self.connection.fetchrow(
            "SELECT lease_owner, lease_generation, lease_expires_at FROM public.grox_orders WHERE order_id=$1",
            self.order_id,
        )
        self.assertIsNone(row["lease_owner"])
        self.assertEqual(row["lease_generation"], -1)
        self.assertIsNone(row["lease_expires_at"])

    async def test_malformed_owned_lease_without_expiry_fails_closed(self):
        await self.connection.execute(
            """
            UPDATE public.grox_orders
            SET lease_owner = $2, lease_generation = 1, lease_expires_at = NULL
            WHERE order_id = $1
            """,
            self.order_id,
            self.owner_a,
        )
        result = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_b
        )
        self.assertIsNone(result)

    async def test_malformed_unowned_lease_with_expiry_fails_closed(self):
        await self.connection.execute(
            """
            UPDATE public.grox_orders
            SET lease_owner = NULL,
                lease_generation = 1,
                lease_expires_at = NOW() + INTERVAL '1 hour'
            WHERE order_id = $1
            """,
            self.order_id,
        )
        result = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_b
        )
        self.assertIsNone(result)
        row = await self.connection.fetchrow(
            "SELECT lease_owner, lease_generation, lease_expires_at FROM public.grox_orders WHERE order_id=$1",
            self.order_id,
        )
        self.assertIsNone(row["lease_owner"])
        self.assertEqual(row["lease_generation"], 1)
        self.assertIsNotNone(row["lease_expires_at"])

    async def test_terminal_finalize_updates_snapshot_and_clears_lease(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        self.assertEqual(generation, 1)
        finalized = await finalize_order_lease(
            self.connection,
            order_id=self.order_id,
            status="COMPLETED",
            payload='{"status":"COMPLETED","result":"verified"}',
            owner_id=self.owner_a,
            generation=generation,
        )
        self.assertTrue(finalized)
        row = await self.connection.fetchrow(
            """
            SELECT status, payload, lease_owner, lease_expires_at, lease_generation
            FROM public.grox_orders WHERE order_id=$1
            """,
            self.order_id,
        )
        self.assertEqual(row["status"], "COMPLETED")
        self.assertEqual(json.loads(row["payload"]), {
            "status": "COMPLETED",
            "result": "verified",
        })
        self.assertIsNone(row["lease_owner"])
        self.assertIsNone(row["lease_expires_at"])
        self.assertEqual(row["lease_generation"], 1)
        self.assertFalse(
            await finalize_order_lease(
                self.connection,
                order_id=self.order_id,
                status="ERROR",
                payload='{"status":"ERROR"}',
                owner_id=self.owner_a,
                generation=generation,
            )
        )
        self.assertIsNone(
            await claim_order_lease(
                self.connection, order_id=self.order_id, owner_id=self.owner_b
            )
        )

    async def _wait_for_postgres_lock_wait(self, application_name):
        """Wait until a competing session is blocked on the order-row fence."""
        deadline = asyncio.get_running_loop().time() + 5
        while asyncio.get_running_loop().time() < deadline:
            wait_event = await self.connection.fetchval(
                """
                SELECT wait_event_type
                FROM pg_catalog.pg_stat_activity
                WHERE application_name = $1
                """,
                application_name,
            )
            if wait_event == "Lock":
                return
            await asyncio.sleep(0.01)
        self.fail(f"PostgreSQL session {application_name!r} did not enter a lock wait")

    async def test_concurrent_authorization_wins_before_terminal_finalize(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        operation_key = "github_publish:finalize-race-auth-first"
        await ensure_operation_planned(
            self.connection,
            order_id=self.order_id,
            operation_key=operation_key,
            provider="github",
            operation_kind="publish_repository",
            provider_identity={"repository": "owner/repo", "branch": "generated/race"},
            fingerprint_version="sha256-json-v1",
            request_fingerprint="sha256:finalize-race-auth-first",
            owner_id=self.owner_a,
            generation=generation,
        )
        application_name = f"grox-auth-first-{uuid.uuid4().hex[:12]}"
        other = await asyncpg.connect(
            DATABASE_URL, server_settings={"application_name": application_name}
        )
        finalize_task = None
        try:
            async with self.connection.transaction():
                await self.connection.fetchrow(
                    "SELECT order_id FROM public.grox_orders WHERE order_id = $1 FOR UPDATE",
                    self.order_id,
                )
                finalize_task = asyncio.create_task(
                    finalize_order_lease(
                        other,
                        order_id=self.order_id,
                        status="ERROR",
                        payload='{"status":"ERROR"}',
                        owner_id=self.owner_a,
                        generation=generation,
                    )
                )
                await self._wait_for_postgres_lock_wait(application_name)
                authorization = await authorize_operation_submission(
                    self.connection,
                    order_id=self.order_id,
                    operation_key=operation_key,
                    owner_id=self.owner_a,
                    generation=generation,
                )
                self.assertIsNotNone(authorization)

            self.assertFalse(await finalize_task)
            row = await self.connection.fetchrow(
                "SELECT status, lease_owner, lease_generation FROM public.grox_orders WHERE order_id = $1",
                self.order_id,
            )
            self.assertEqual(row["status"], "WAITING_TZ")
            self.assertEqual(row["lease_owner"], self.owner_a)
            self.assertEqual(row["lease_generation"], generation)
        finally:
            if finalize_task is not None and not finalize_task.done():
                finalize_task.cancel()
                await asyncio.gather(finalize_task, return_exceptions=True)
            await other.close()

    async def test_terminal_finalize_wins_before_concurrent_authorization(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        operation_key = "github_publish:finalize-race-finalize-first"
        await ensure_operation_planned(
            self.connection,
            order_id=self.order_id,
            operation_key=operation_key,
            provider="github",
            operation_kind="publish_repository",
            provider_identity={"repository": "owner/repo", "branch": "generated/race"},
            fingerprint_version="sha256-json-v1",
            request_fingerprint="sha256:finalize-race-finalize-first",
            owner_id=self.owner_a,
            generation=generation,
        )
        application_name = f"grox-finalize-first-{uuid.uuid4().hex[:12]}"
        other = await asyncpg.connect(
            DATABASE_URL, server_settings={"application_name": application_name}
        )
        authorization_task = None
        try:
            async with self.connection.transaction():
                await self.connection.fetchrow(
                    "SELECT order_id FROM public.grox_orders WHERE order_id = $1 FOR UPDATE",
                    self.order_id,
                )
                authorization_task = asyncio.create_task(
                    authorize_operation_submission(
                        other,
                        order_id=self.order_id,
                        operation_key=operation_key,
                        owner_id=self.owner_a,
                        generation=generation,
                    )
                )
                await self._wait_for_postgres_lock_wait(application_name)
                finalized = await finalize_order_lease(
                    self.connection,
                    order_id=self.order_id,
                    status="COMPLETED",
                    payload='{"status":"COMPLETED"}',
                    owner_id=self.owner_a,
                    generation=generation,
                )
                self.assertTrue(finalized)

            with self.assertRaises(OperationLeaseLost):
                await authorization_task
            row = await self.connection.fetchrow(
                "SELECT status, lease_owner, lease_expires_at FROM public.grox_orders WHERE order_id = $1",
                self.order_id,
            )
            self.assertEqual(row["status"], "COMPLETED")
            self.assertIsNone(row["lease_owner"])
            self.assertIsNone(row["lease_expires_at"])
        finally:
            if authorization_task is not None and not authorization_task.done():
                authorization_task.cancel()
                await asyncio.gather(authorization_task, return_exceptions=True)
            await other.close()

    async def test_terminal_finalize_blocks_unknown_provider_effect_but_allows_interrupted_recovery(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        operation = await ensure_operation_planned(
            self.connection,
            order_id=self.order_id,
            operation_key="render_create:unresolved-finalize-test",
            provider="render",
            operation_kind="create_service",
            provider_identity={"service_name": "grox-unresolved-finalize-test"},
            fingerprint_version="sha256-json-v1",
            request_fingerprint="sha256:unresolved-finalize-test",
            owner_id=self.owner_a,
            generation=generation,
        )
        authorization = await authorize_operation_submission(
            self.connection,
            order_id=self.order_id,
            operation_key=operation.operation.operation_key,
            owner_id=self.owner_a,
            generation=generation,
        )
        self.assertIsNotNone(authorization)
        await record_operation_observation(
            self.connection,
            order_id=self.order_id,
            operation_key=operation.operation.operation_key,
            expected_state="SUBMISSION_POSSIBLE",
            observation_state="OUTCOME_UNKNOWN",
            evidence={"reason": "provider response timed out"},
            owner_id=self.owner_a,
            generation=generation,
        )

        # A generic ERROR terminalization must not strand an ambiguous
        # external side effect outside the explicit recovery workflow.
        finalized_error = await finalize_order_lease(
            self.connection,
            order_id=self.order_id,
            status="ERROR",
            payload='{"status":"ERROR"}',
            owner_id=self.owner_a,
            generation=generation,
        )
        self.assertFalse(finalized_error)
        row = await self.connection.fetchrow(
            "SELECT status, lease_owner, lease_generation FROM public.grox_orders WHERE order_id=$1",
            self.order_id,
        )
        self.assertEqual(row["status"], "WAITING_TZ")
        self.assertEqual(row["lease_owner"], self.owner_a)
        self.assertEqual(row["lease_generation"], generation)

        # INTERRUPTED is the deliberate handoff state and must remain
        # available even while the provider operation is unresolved.
        interrupted = await finalize_order_lease(
            self.connection,
            order_id=self.order_id,
            status="INTERRUPTED",
            payload='{"status":"INTERRUPTED"}',
            owner_id=self.owner_a,
            generation=generation,
        )
        self.assertTrue(interrupted)
        self.assertTrue(await prepare_order_for_resume(
            self.connection, order_id=self.order_id
        ))
        successor_generation = await claim_resumable_order_lease(
            self.connection,
            order_id=self.order_id,
            owner_id=self.owner_b,
            expected_status="IN_PROGRESS",
        )
        self.assertEqual(successor_generation, generation + 1)

        # Once the successor records verified provider evidence, ordinary
        # terminal completion is allowed again.
        await record_operation_observation(
            self.connection,
            order_id=self.order_id,
            operation_key=operation.operation.operation_key,
            expected_state="OUTCOME_UNKNOWN",
            observation_state="CONFIRMED",
            evidence={"service_id": "srv_verified", "reconciled": True},
            owner_id=self.owner_b,
            generation=successor_generation,
        )
        finalized_completed = await finalize_order_lease(
            self.connection,
            order_id=self.order_id,
            status="COMPLETED",
            payload='{"status":"COMPLETED"}',
            owner_id=self.owner_b,
            generation=successor_generation,
        )
        self.assertTrue(finalized_completed)
        final_row = await self.connection.fetchrow(
            "SELECT status, lease_owner, lease_expires_at FROM public.grox_orders WHERE order_id=$1",
            self.order_id,
        )
        self.assertEqual(final_row["status"], "COMPLETED")
        self.assertIsNone(final_row["lease_owner"])
        self.assertIsNone(final_row["lease_expires_at"])


    async def test_expired_owner_cannot_finalize_after_successor_claim(self):
        first_generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        await self.connection.execute(
            "UPDATE public.grox_orders SET lease_expires_at=NOW()-INTERVAL '1 second' WHERE order_id=$1",
            self.order_id,
        )
        second_generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_b
        )
        self.assertEqual((first_generation, second_generation), (1, 2))
        self.assertFalse(
            await finalize_order_lease(
                self.connection,
                order_id=self.order_id,
                status="COMPLETED",
                payload='{"status":"COMPLETED","owner":"stale"}',
                owner_id=self.owner_a,
                generation=first_generation,
            )
        )
        row = await self.connection.fetchrow(
            "SELECT status, lease_owner, lease_generation FROM public.grox_orders WHERE order_id=$1",
            self.order_id,
        )
        self.assertEqual(row["status"], "WAITING_TZ")
        self.assertEqual(row["lease_owner"], self.owner_b)
        self.assertEqual(row["lease_generation"], 2)

    async def test_expired_finalize_and_takeover_cannot_both_succeed(self):
        second = await asyncpg.connect(DATABASE_URL)
        try:
            first_generation = await claim_order_lease(
                self.connection, order_id=self.order_id, owner_id=self.owner_a
            )
            await self.connection.execute(
                "UPDATE public.grox_orders SET lease_expires_at=NOW()-INTERVAL '1 second' WHERE order_id=$1",
                self.order_id,
            )
            finalize_result, takeover_generation = await asyncio.gather(
                finalize_order_lease(
                    self.connection,
                    order_id=self.order_id,
                    status="COMPLETED",
                    payload='{"status":"COMPLETED"}',
                    owner_id=self.owner_a,
                    generation=first_generation,
                ),
                claim_order_lease(
                    second, order_id=self.order_id, owner_id=self.owner_b
                ),
            )
            self.assertFalse(finalize_result)
            self.assertEqual(takeover_generation, 2)
            row = await second.fetchrow(
                "SELECT status, lease_owner, lease_generation FROM public.grox_orders WHERE order_id=$1",
                self.order_id,
            )
            self.assertEqual(row["status"], "WAITING_TZ")
            self.assertEqual(row["lease_owner"], self.owner_b)
            self.assertEqual(row["lease_generation"], 2)
        finally:
            await second.close()

    async def test_cancelled_inflight_renewal_leaves_context_fenced(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        original_expiry = await self.connection.fetchval(
            "SELECT lease_expires_at FROM public.grox_orders WHERE order_id=$1",
            self.order_id,
        )
        blocker = await asyncpg.connect(DATABASE_URL)
        pool = await asyncpg.create_pool(
            DATABASE_URL, min_size=1, max_size=1, command_timeout=30
        )
        transaction = blocker.transaction()
        blocker_transaction_open = False
        worker = asyncio.create_task(asyncio.Event().wait())
        context = OrderLeaseContext(
            pool,
            order_id=self.order_id,
            owner_id=self.owner_a,
            generation=generation,
            lease_seconds=90,
            heartbeat_interval_seconds=0.01,
            renew_timeout_seconds=0.1,
        )
        order = LeaseTestOrder(
            order_id=self.order_id,
            discord_message_id=self.order_id + 1,
            client_id=self.order_id + 2,
            status="COMPLETED",
        )
        try:
            await transaction.start()
            blocker_transaction_open = True
            await blocker.fetchrow(
                "SELECT order_id FROM public.grox_orders WHERE order_id=$1 FOR UPDATE",
                self.order_id,
            )
            context.start_heartbeat(worker)

            async def renewal_is_blocked():
                while True:
                    blocked = await self.connection.fetchval(
                        """
                        SELECT EXISTS (
                            SELECT 1
                            FROM pg_stat_activity
                            WHERE datname = current_database()
                              AND wait_event_type = 'Lock'
                              AND query ILIKE '%UPDATE public.grox_orders%'
                        )
                        """
                    )
                    if blocked:
                        return
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(renewal_is_blocked(), timeout=5)
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(worker, timeout=2)
            self.assertTrue(context.lost)

            # PostgreSQL may have committed the in-flight renewal before its
            # cancellation reached the server. This is an availability risk:
            # takeover can be delayed, but the context must remain fail-closed.
            await transaction.commit()
            blocker_transaction_open = False
            async with asyncio.timeout(5):
                async with pool.acquire():
                    pass

            observed = await self.connection.fetchrow(
                """
                SELECT lease_owner, lease_generation, lease_expires_at, status
                FROM public.grox_orders WHERE order_id=$1
                """,
                self.order_id,
            )
            self.assertEqual(observed["lease_owner"], self.owner_a)
            self.assertEqual(observed["lease_generation"], generation)
            self.assertEqual(observed["status"], "WAITING_TZ")
            self.assertGreaterEqual(observed["lease_expires_at"], original_expiry)

            with self.assertRaisesRegex(
                RuntimeError, "lease heartbeat has lost ownership"
            ):
                await context.save_active(order)
            with self.assertRaisesRegex(
                RuntimeError, "lost ownership before finalization"
            ):
                await context.finalize(order)

            final_row = await self.connection.fetchrow(
                "SELECT status, payload FROM public.grox_orders WHERE order_id=$1",
                self.order_id,
            )
            self.assertEqual(final_row["status"], "WAITING_TZ")
            self.assertEqual(json.loads(final_row["payload"]), {})
        finally:
            if blocker_transaction_open:
                await transaction.rollback()
            await context.stop_heartbeat()
            if not worker.done():
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
            await pool.close()
            await blocker.close()

    async def test_terminal_order_cannot_be_claimed(self):
        await self.connection.execute(
            "UPDATE public.grox_orders SET status='COMPLETED' WHERE order_id=$1",
            self.order_id,
        )
        result = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        self.assertIsNone(result)


    async def test_render_recovery_identity_cas_rejects_changed_identity(self):
        second = await asyncpg.connect(DATABASE_URL)
        expected = {
            "render_service_name": "grox-order-test",
            "project_repo_path": "owner/repo",
            "project_branch": "main",
        }
        try:
            await self.connection.execute(
                "UPDATE public.grox_orders SET status='INTERRUPTED', payload=$2::jsonb WHERE order_id=$1",
                self.order_id,
                json.dumps(expected),
            )

            # The recovery worker reads its snapshot on one connection. A
            # second worker changes persisted identity before the first
            # connection attempts its compare-and-set update.
            for field, changed in (
                ("render_service_name", "grox-order-replaced"),
                ("project_repo_path", "owner/other-repo"),
                ("project_branch", "release"),
            ):
                await second.execute(
                    "UPDATE public.grox_orders SET payload=$2::jsonb WHERE order_id=$1",
                    self.order_id,
                    json.dumps(expected),
                )
                snapshot = await self.connection.fetchrow(
                    "SELECT status, payload FROM public.grox_orders WHERE order_id=$1",
                    self.order_id,
                )
                self.assertEqual(snapshot["status"], "INTERRUPTED")
                scanned_identity = json.loads(snapshot["payload"])

                changed_payload = {**expected, field: changed}
                await second.execute(
                    "UPDATE public.grox_orders SET payload=$2::jsonb WHERE order_id=$1",
                    self.order_id,
                    json.dumps(changed_payload),
                )
                result = await self.connection.execute(
                    """
                    UPDATE public.grox_orders
                    SET status='DEPLOYMENT_RECOVERED',
                        payload = payload || $2::jsonb,
                        updated_at = NOW()
                    WHERE order_id = $1
                      AND status = 'INTERRUPTED'
                      AND (
                            COALESCE(payload->>'render_service_id', '') = ''
                            OR payload->>'render_service_id' = $3
                      )
                      AND COALESCE(payload->>'render_service_name', '') = $4
                      AND COALESCE(payload->>'project_repo_path', '') = $5
                      AND COALESCE(payload->>'project_branch', '') = $6
                    """,
                    self.order_id,
                    json.dumps({"render_service_id": "srv-recovered"}),
                    "",
                    scanned_identity["render_service_name"],
                    scanned_identity["project_repo_path"],
                    scanned_identity["project_branch"],
                )
                self.assertEqual(result, "UPDATE 0", field)
                row = await self.connection.fetchrow(
                    "SELECT status, payload FROM public.grox_orders WHERE order_id=$1",
                    self.order_id,
                )
                self.assertEqual(row["status"], "INTERRUPTED", field)
                self.assertNotIn("render_service_id", json.loads(row["payload"]), field)
        finally:
            await second.close()


    async def test_paused_worker_cannot_write_after_successor_takeover(self):
        worker_a_connection = await asyncpg.connect(DATABASE_URL)
        worker_b_connection = await asyncpg.connect(DATABASE_URL)
        worker_a_claimed = asyncio.Event()
        resume_worker_a = asyncio.Event()

        async def paused_worker_a():
            generation = await claim_order_lease(
                worker_a_connection,
                order_id=self.order_id,
                owner_id=self.owner_a,
            )
            worker_a_claimed.set()
            await resume_worker_a.wait()
            stale_save = await save_active_order_snapshot(
                worker_a_connection,
                order_id=self.order_id,
                discord_message_id=self.order_id + 1,
                client_id=self.order_id + 2,
                status="IN_PROGRESS",
                payload='{"worker":"A","stale":true}',
                owner_id=self.owner_a,
                generation=generation,
            )
            stale_finalize = await finalize_order_lease(
                worker_a_connection,
                order_id=self.order_id,
                status="COMPLETED",
                payload='{"worker":"A","stale":true}',
                owner_id=self.owner_a,
                generation=generation,
            )
            return generation, stale_save, stale_finalize

        worker_a_task = asyncio.create_task(paused_worker_a())
        try:
            await asyncio.wait_for(worker_a_claimed.wait(), timeout=5)
            blocked_generation = await claim_order_lease(
                worker_b_connection,
                order_id=self.order_id,
                owner_id=self.owner_b,
            )
            self.assertIsNone(blocked_generation)

            # Simulate lease expiry while worker A is paused in application
            # code. Worker B can take over, but A's still-open connection and
            # stale process must not be able to write or finalize afterward.
            await self.connection.execute(
                """
                UPDATE public.grox_orders
                SET lease_expires_at = NOW() - INTERVAL '1 second'
                WHERE order_id = $1
                """,
                self.order_id,
            )
            worker_b_generation = await claim_order_lease(
                worker_b_connection,
                order_id=self.order_id,
                owner_id=self.owner_b,
            )
            self.assertEqual(worker_b_generation, 2)

            resume_worker_a.set()
            worker_a_generation, stale_save, stale_finalize = await asyncio.wait_for(
                worker_a_task, timeout=5
            )
            self.assertEqual(worker_a_generation, 1)
            self.assertFalse(stale_save)
            self.assertFalse(stale_finalize)

            self.assertTrue(
                await save_active_order_snapshot(
                    worker_b_connection,
                    order_id=self.order_id,
                    discord_message_id=self.order_id + 1,
                    client_id=self.order_id + 2,
                    status="IN_PROGRESS",
                    payload='{"worker":"B","current":true}',
                    owner_id=self.owner_b,
                    generation=worker_b_generation,
                )
            )
            self.assertTrue(
                await finalize_order_lease(
                    worker_b_connection,
                    order_id=self.order_id,
                    status="COMPLETED",
                    payload='{"worker":"B","result":"verified"}',
                    owner_id=self.owner_b,
                    generation=worker_b_generation,
                )
            )
            row = await self.connection.fetchrow(
                """
                SELECT status, payload, lease_owner, lease_generation
                FROM public.grox_orders
                WHERE order_id = $1
                """,
                self.order_id,
            )
            self.assertEqual(row["status"], "COMPLETED")
            self.assertEqual(
                json.loads(row["payload"]),
                {"worker": "B", "result": "verified"},
            )
            self.assertIsNone(row["lease_owner"])
            self.assertEqual(row["lease_generation"], 2)
        finally:
            resume_worker_a.set()
            if not worker_a_task.done():
                await asyncio.gather(worker_a_task, return_exceptions=True)
            await worker_a_connection.close()
            await worker_b_connection.close()


    async def test_startup_recovery_contract_only_interrupts_expired_owned_leases(self):
        # Only a complete, valid, expired lease (owner + positive generation
        # + expiry) may be interrupted. Legacy and malformed tuples fail closed.
        base = self.order_id + 100
        rows = [
            (base + 1, self.owner_a, 1, "NOW() + INTERVAL '60 seconds'", "live"),
            (base + 2, self.owner_b, 1, "NOW() - INTERVAL '1 second'", "expired"),
            (base + 3, None, 0, "NULL", "unowned"),
            (base + 4, self.owner_a, 1, "NULL", "owner_without_expiry"),
            (base + 5, None, 1, "NOW() - INTERVAL '1 second'", "expiry_without_owner"),
            (base + 6, self.owner_a, 0, "NOW() - INTERVAL '1 second'", "owner_with_zero_generation"),
        ]
        try:
            for order_id, owner, generation, expiry_expr, _label in rows:
                await self.connection.execute(
                    f"""
                    INSERT INTO public.grox_orders
                        (order_id, discord_message_id, client_id, status, payload,
                         lease_owner, lease_generation, lease_expires_at)
                    VALUES ($1, $2, $3, 'IN_PROGRESS', '{{}}'::jsonb,
                            $4, $5, {expiry_expr})
                    """,
                    order_id, order_id + 1000, order_id + 2000, owner, generation,
                )

            # Safe candidate: only a structurally valid, expired lease whose
            # generation proves that it was actually claimed.
            result = await self.connection.execute(
                """
                UPDATE public.grox_orders
                SET status = 'INTERRUPTED',
                    payload = jsonb_set(
                        payload, '{status}', to_jsonb('INTERRUPTED'::text), true
                    ),
                    updated_at = NOW()
                WHERE status IN ('WAITING_TZ', 'IN_PROGRESS')
                  AND lease_owner IS NOT NULL
                  AND lease_generation >= 1
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at <= clock_timestamp()
                """
            )
            self.assertEqual(result, "UPDATE 1")

            found = await self.connection.fetch(
                """
                SELECT order_id, status, lease_owner, lease_generation, lease_expires_at
                FROM public.grox_orders
                WHERE order_id = ANY($1::bigint[])
                ORDER BY order_id
                """,
                [item[0] for item in rows],
            )
            by_id = {row["order_id"]: row for row in found}
            self.assertEqual(by_id[base + 1]["status"], "IN_PROGRESS")
            self.assertEqual(by_id[base + 2]["status"], "INTERRUPTED")
            self.assertEqual(by_id[base + 3]["status"], "IN_PROGRESS")
            self.assertEqual(by_id[base + 4]["status"], "IN_PROGRESS")
            self.assertEqual(by_id[base + 5]["status"], "IN_PROGRESS")
            self.assertEqual(by_id[base + 6]["status"], "IN_PROGRESS")
        finally:
            await self.connection.execute(
                "DELETE FROM public.grox_orders WHERE order_id BETWEEN $1 AND $2",
                base + 1, base + 6,
            )


    async def test_operation_ledger_planned_authorize_and_confirm(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        self.assertEqual(generation, 1)
        kwargs = dict(
            order_id=self.order_id,
            operation_key="render_create:service-test",
            provider="render",
            operation_kind="create_service",
            provider_identity={"service_name": "grox-test-service", "branch": "main"},
            fingerprint_version="sha256-json-v1",
            request_fingerprint="sha256:example-fingerprint",
            owner_id=self.owner_a,
            generation=generation,
        )
        planned = await ensure_operation_planned(self.connection, **kwargs)
        self.assertIs(planned.outcome, OperationOutcome.CREATED)
        self.assertEqual(planned.operation.state, "PLANNED")

        with self.assertRaises(asyncpg.PostgresError):
            await self.connection.execute(
                """
                UPDATE public.grox_order_operations
                SET state = 'CONFIRMED', confirmed_at = NOW(), result = '{}'::jsonb
                WHERE operation_id = $1
                """,
                planned.operation.operation_id,
            )
        with self.assertRaises(asyncpg.PostgresError):
            await self.connection.execute(
                """
                UPDATE public.grox_order_operations
                SET state = 'SUBMISSION_POSSIBLE', submission_possible_at = NOW()
                WHERE operation_id = $1
                """,
                planned.operation.operation_id,
            )

        existing = await ensure_operation_planned(self.connection, **kwargs)
        self.assertIs(existing.outcome, OperationOutcome.ALREADY_EXISTS)
        self.assertEqual(existing.operation.operation_id, planned.operation.operation_id)

        authorized = await authorize_operation_submission(
            self.connection,
            order_id=self.order_id,
            operation_key=kwargs["operation_key"],
            owner_id=self.owner_a,
            generation=generation,
        )
        self.assertIsNotNone(authorized)
        result, permission = authorized
        self.assertIs(result.outcome, OperationOutcome.SUBMISSION_AUTHORIZED)
        self.assertEqual(permission.attempt_number, 1)
        self.assertEqual(result.operation.state, "SUBMISSION_POSSIBLE")
        self.assertEqual(result.operation.attempt_count, 1)

        attempt = await self.connection.fetchrow(
            """
            SELECT attempt_number, owner_generation
            FROM public.grox_order_operation_attempts
            WHERE operation_id = $1
            """,
            planned.operation.operation_id,
        )
        self.assertEqual(attempt["attempt_number"], 1)
        self.assertEqual(attempt["owner_generation"], generation)

        with self.assertRaises(asyncpg.PostgresError):
            await self.connection.execute(
                """
                UPDATE public.grox_order_operations
                SET last_owner_generation = $2
                WHERE operation_id = $1
                """,
                planned.operation.operation_id, generation + 1,
            )
        with self.assertRaises(asyncpg.PostgresError):
            await self.connection.execute(
                """
                UPDATE public.grox_order_operation_attempts
                SET owner_generation = $2
                WHERE operation_id = $1 AND attempt_number = 1
                """,
                planned.operation.operation_id, generation + 1,
            )
        with self.assertRaises(asyncpg.PostgresError):
            await self.connection.execute(
                """
                DELETE FROM public.grox_order_operation_attempts
                WHERE operation_id = $1 AND attempt_number = 1
                """,
                planned.operation.operation_id,
            )

        unknown = await record_operation_observation(
            self.connection,
            order_id=self.order_id,
            operation_key=kwargs["operation_key"],
            expected_state="SUBMISSION_POSSIBLE",
            observation_state="OUTCOME_UNKNOWN",
            evidence={"lookup": "not_found_yet", "accepted_request_may_be_pending": True},
            owner_id=self.owner_a,
            generation=generation,
        )
        self.assertEqual(unknown.operation.state, "OUTCOME_UNKNOWN")

        with self.assertRaisesRegex(ValueError, "advance operation state"):
            await record_operation_observation(
                self.connection,
                order_id=self.order_id,
                operation_key=kwargs["operation_key"],
                expected_state="OUTCOME_UNKNOWN",
                observation_state="OUTCOME_UNKNOWN",
                evidence={"lookup": "still_not_found"},
                owner_id=self.owner_a,
                generation=generation,
            )

        confirmed = await record_operation_observation(
            self.connection,
            order_id=self.order_id,
            operation_key=kwargs["operation_key"],
            expected_state="OUTCOME_UNKNOWN",
            observation_state="CONFIRMED",
            evidence={"service_id": "srv_test", "verified": True},
            owner_id=self.owner_a,
            generation=generation,
        )
        self.assertIs(confirmed.outcome, OperationOutcome.OBSERVATION_RECORDED)
        self.assertEqual(confirmed.operation.state, "CONFIRMED")
        self.assertEqual(confirmed.operation.attempt_count, 1)
        self.assertEqual(
            confirmed.operation.result,
            {"service_id": "srv_test", "verified": True},
        )
        observations = await self.connection.fetch(
            """
            SELECT from_state, to_state, evidence
            FROM public.grox_order_operation_observations
            WHERE operation_id = $1
            ORDER BY observed_at
            """,
            planned.operation.operation_id,
        )
        self.assertEqual(
            [(row["from_state"], row["to_state"]) for row in observations],
            [("SUBMISSION_POSSIBLE", "OUTCOME_UNKNOWN"), ("OUTCOME_UNKNOWN", "CONFIRMED")],
        )

        with self.assertRaises(asyncpg.PostgresError):
            await self.connection.execute(
                """
                UPDATE public.grox_order_operation_observations
                SET evidence = '{"rewritten": true}'::jsonb
                WHERE operation_id = $1
                """,
                planned.operation.operation_id,
            )

        with self.assertRaises(OperationStateConflict):
            await record_operation_observation(
                self.connection,
                order_id=self.order_id,
                operation_key=kwargs["operation_key"],
                expected_state="SUBMISSION_POSSIBLE",
                observation_state="OUTCOME_UNKNOWN",
                evidence={"late": True},
                owner_id=self.owner_a,
                generation=generation,
            )

        with self.assertRaises(asyncpg.PostgresError):
            await self.connection.execute(
                """
                UPDATE public.grox_order_operations
                SET result = '{"rewritten": true}'::jsonb
                WHERE operation_id = $1
                """,
                planned.operation.operation_id,
            )
        with self.assertRaises(asyncpg.PostgresError):
            await self.connection.execute(
                """
                DELETE FROM public.grox_order_operations
                WHERE operation_id = $1
                """,
                planned.operation.operation_id,
            )

    async def test_operation_ledger_rejects_stale_owner_and_identity_reuse(self):
        first_generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        kwargs = dict(
            order_id=self.order_id,
            operation_key="github_publish:repo-main",
            provider="github",
            operation_kind="publish_repository",
            provider_identity={"repository": "owner/repo", "branch": "main"},
            fingerprint_version="sha256-json-v1",
            request_fingerprint="sha256:repo-content",
            owner_id=self.owner_a,
            generation=first_generation,
        )
        planned = await ensure_operation_planned(self.connection, **kwargs)

        with self.assertRaises(OperationIdentityConflict):
            await ensure_operation_planned(
                self.connection, **{**kwargs, "provider_identity": {"repository": "owner/other", "branch": "main"}}
            )

        await self.connection.execute(
            "UPDATE public.grox_orders SET lease_expires_at = NOW() - INTERVAL '1 second' WHERE order_id = $1",
            self.order_id,
        )
        second_generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_b
        )
        self.assertEqual(second_generation, first_generation + 1)

        with self.assertRaises(OperationLeaseLost):
            await authorize_operation_submission(
                self.connection,
                order_id=self.order_id,
                operation_key=kwargs["operation_key"],
                owner_id=self.owner_a,
                generation=first_generation,
            )

        successor_existing = await ensure_operation_planned(
            self.connection,
            **{**kwargs, "owner_id": self.owner_b, "generation": second_generation},
        )
        self.assertIs(successor_existing.outcome, OperationOutcome.ALREADY_EXISTS)
        self.assertEqual(successor_existing.operation.operation_id, planned.operation.operation_id)

        authorized = await authorize_operation_submission(
            self.connection,
            order_id=self.order_id,
            operation_key=kwargs["operation_key"],
            owner_id=self.owner_b,
            generation=second_generation,
        )
        self.assertEqual(authorized[0].operation.last_owner_generation, second_generation)

    async def test_submission_state_and_attempt_history_roll_back_together(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        key = "github_publish:attempt-rollback"
        planned = await ensure_operation_planned(
            self.connection,
            order_id=self.order_id,
            operation_key=key,
            provider="github",
            operation_kind="publish_repository",
            provider_identity={"repository": "owner/attempt-rollback", "branch": "main"},
            fingerprint_version="sha256-json-v1",
            request_fingerprint="sha256:attempt-rollback",
            owner_id=self.owner_a,
            generation=generation,
        )

        with self.assertRaisesRegex(RuntimeError, "force outer rollback"):
            async with self.connection.transaction():
                authorized = await authorize_operation_submission(
                    self.connection,
                    order_id=self.order_id,
                    operation_key=key,
                    owner_id=self.owner_a,
                    generation=generation,
                )
                self.assertIsNotNone(authorized)
                raise RuntimeError("force outer rollback")

        row = await self.connection.fetchrow(
            """
            SELECT state, attempt_count
            FROM public.grox_order_operations
            WHERE operation_id = $1
            """,
            planned.operation.operation_id,
        )
        attempt_count = await self.connection.fetchval(
            """
            SELECT COUNT(*) FROM public.grox_order_operation_attempts
            WHERE operation_id = $1
            """,
            planned.operation.operation_id,
        )
        self.assertEqual(row["state"], "PLANNED")
        self.assertEqual(row["attempt_count"], 0)
        self.assertEqual(attempt_count, 0)

    async def test_no_effect_operation_cannot_be_retried_without_quiescence_gate(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        key = "render_create:no-effect-terminal"
        planned = await ensure_operation_planned(
            self.connection,
            order_id=self.order_id,
            operation_key=key,
            provider="render",
            operation_kind="create_service",
            provider_identity={"service_name": "grox-no-effect-terminal"},
            fingerprint_version="sha256-json-v1",
            request_fingerprint="sha256:no-effect-terminal",
            owner_id=self.owner_a,
            generation=generation,
        )
        authorization = await authorize_operation_submission(
            self.connection,
            order_id=self.order_id,
            operation_key=key,
            owner_id=self.owner_a,
            generation=generation,
        )
        self.assertIsNotNone(authorization)
        rejected = await record_operation_observation(
            self.connection,
            order_id=self.order_id,
            operation_key=key,
            expected_state="SUBMISSION_POSSIBLE",
            observation_state="REJECTED_NO_EFFECT",
            evidence={
                "provider_response": "definitive_rejection",
                "sender_quiesced": False,
            },
            owner_id=self.owner_a,
            generation=generation,
        )
        self.assertEqual(rejected.operation.state, "REJECTED_NO_EFFECT")
        self.assertEqual(rejected.operation.attempt_count, 1)

        # The schema deliberately has no retry transition yet. A provider
        # rejection alone is insufficient until a reviewed quiescence gate
        # exists in the production helper and recovery policy.
        with self.assertRaises(asyncpg.PostgresError):
            await self.connection.execute(
                """
                UPDATE public.grox_order_operations
                SET state = 'PLANNED', confirmed_at = NULL
                WHERE operation_id = $1
                """,
                planned.operation.operation_id,
            )
        row = await self.connection.fetchrow(
            """
            SELECT state, attempt_count
            FROM public.grox_order_operations
            WHERE operation_id = $1
            """,
            planned.operation.operation_id,
        )
        self.assertEqual(row["state"], "REJECTED_NO_EFFECT")
        self.assertEqual(row["attempt_count"], 1)

    async def test_operation_ledger_concurrent_same_key_creates_one_row(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        second = await asyncpg.connect(DATABASE_URL)
        kwargs = dict(
            order_id=self.order_id,
            operation_key="discord_notice:thread-1",
            provider="discord",
            operation_kind="delivery_notice",
            provider_identity={"channel_id": "channel-1", "notification_key": "notice-1"},
            fingerprint_version="sha256-json-v1",
            request_fingerprint="sha256:notice",
            owner_id=self.owner_a,
            generation=generation,
        )
        try:
            results = await asyncio.gather(
                ensure_operation_planned(self.connection, **kwargs),
                ensure_operation_planned(second, **kwargs),
            )
            self.assertEqual(
                {result.outcome for result in results},
                {OperationOutcome.CREATED, OperationOutcome.ALREADY_EXISTS},
            )
            count = await self.connection.fetchval(
                """
                SELECT COUNT(*) FROM public.grox_order_operations
                WHERE order_id = $1 AND operation_key = $2
                """,
                self.order_id, kwargs["operation_key"],
            )
            self.assertEqual(count, 1)
        finally:
            await second.close()


    async def test_interrupted_order_can_be_prepared_for_explicit_resume(self):
        await self.connection.execute(
            "UPDATE public.grox_orders SET status='INTERRUPTED' WHERE order_id=$1",
            self.order_id,
        )

        prepared = await prepare_order_for_resume(
            self.connection, order_id=self.order_id
        )

        self.assertTrue(prepared)
        status = await self.connection.fetchval(
            "SELECT status FROM public.grox_orders WHERE order_id=$1",
            self.order_id,
        )
        self.assertEqual(status, "IN_PROGRESS")
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_b
        )
        self.assertEqual(generation, 1)

    async def test_recovered_deployment_can_be_prepared_for_completion_notice_recovery(self):
        await self.connection.execute(
            "UPDATE public.grox_orders SET status='DEPLOYMENT_RECOVERED' WHERE order_id=$1",
            self.order_id,
        )

        prepared = await prepare_order_for_resume(
            self.connection, order_id=self.order_id
        )

        self.assertTrue(prepared)
        status = await self.connection.fetchval(
            "SELECT status FROM public.grox_orders WHERE order_id=$1",
            self.order_id,
        )
        self.assertEqual(status, "IN_PROGRESS")

    async def test_resume_preparation_never_clears_a_live_lease(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        await self.connection.execute(
            "UPDATE public.grox_orders SET status='INTERRUPTED' WHERE order_id=$1",
            self.order_id,
        )

        prepared = await prepare_order_for_resume(
            self.connection, order_id=self.order_id
        )

        self.assertFalse(prepared)
        owner = await self.connection.fetchval(
            "SELECT lease_owner FROM public.grox_orders WHERE order_id=$1",
            self.order_id,
        )
        self.assertEqual(owner, self.owner_a)
        self.assertEqual(generation, 1)

    async def test_expired_interrupted_lease_can_be_prepared_for_resume(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        await self.connection.execute(
            """
            UPDATE public.grox_orders
            SET status='INTERRUPTED',
                lease_expires_at=NOW() - INTERVAL '1 second'
            WHERE order_id=$1
            """,
            self.order_id,
        )

        prepared = await prepare_order_for_resume(
            self.connection, order_id=self.order_id
        )

        self.assertTrue(prepared)
        owner = await self.connection.fetchval(
            "SELECT lease_owner FROM public.grox_orders WHERE order_id=$1",
            self.order_id,
        )
        self.assertIsNone(owner)
        self.assertEqual(generation, 1)

    async def test_provider_operation_read_requires_exact_live_lease(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        await ensure_operation_planned(
            self.connection,
            order_id=self.order_id,
            operation_key="github_publish:resume",
            provider="github",
            operation_kind="publish_repository",
            provider_identity={"repository": "owner/repo", "file_manifest": {"main.py": "a" * 40}},
            fingerprint_version="sha256-json-v1",
            request_fingerprint="sha256:resume",
            owner_id=self.owner_a,
            generation=generation,
        )

        operation = await get_provider_operation(
            self.connection,
            order_id=self.order_id,
            operation_key="github_publish:resume",
            owner_id=self.owner_a,
            generation=generation,
        )

        self.assertEqual(operation.state, "PLANNED")
        self.assertEqual(
            operation.provider_identity["file_manifest"],
            {"main.py": "a" * 40},
        )

        await self.connection.execute(
            "UPDATE public.grox_orders SET lease_expires_at = NOW() - INTERVAL '1 second' WHERE order_id=$1",
            self.order_id,
        )
        generation_b = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_b
        )
        with self.assertRaises(OperationLeaseLost):
            await get_provider_operation(
                self.connection,
                order_id=self.order_id,
                operation_key="github_publish:resume",
                owner_id=self.owner_a,
                generation=generation,
            )

        successor_read = await get_provider_operation(
            self.connection,
            order_id=self.order_id,
            operation_key="github_publish:resume",
            owner_id=self.owner_b,
            generation=generation_b,
        )
        self.assertEqual(successor_read.state, "PLANNED")

    async def test_late_sender_barrier_prevents_retry_after_negative_lookup(self):
        class BarrierProvider:
            def __init__(self):
                self.accepted = asyncio.Event()
                self.finish = asyncio.Event()
                self.create_calls = 0
                self.resources = {}

            async def create(self, identity):
                self.create_calls += 1
                self.accepted.set()
                await self.finish.wait()
                self.resources[identity["service_name"]] = {
                    "service_id": "srv_late_sender",
                    "service_name": identity["service_name"],
                }
                return self.resources[identity["service_name"]]

            async def lookup(self, service_name):
                return self.resources.get(service_name)

        worker_a = await asyncpg.connect(DATABASE_URL)
        worker_b = await asyncpg.connect(DATABASE_URL)
        provider = BarrierProvider()
        create_task = None
        try:
            generation_a = await claim_order_lease(
                worker_a, order_id=self.order_id, owner_id=self.owner_a
            )
            self.assertEqual(generation_a, 1)
            key = "render_create:late-sender"
            identity = {"service_name": "grox-late-sender"}
            await ensure_operation_planned(
                worker_a,
                order_id=self.order_id,
                operation_key=key,
                provider="render",
                operation_kind="create_service",
                provider_identity=identity,
                fingerprint_version="sha256-json-v1",
                request_fingerprint="sha256:late-sender",
                owner_id=self.owner_a,
                generation=generation_a,
            )
            authorized_a = await authorize_operation_submission(
                worker_a,
                order_id=self.order_id,
                operation_key=key,
                owner_id=self.owner_a,
                generation=generation_a,
            )
            self.assertIsNotNone(authorized_a)

            # Pause A after its durable submission authorization but before
            # the provider call. This is the dangerous late-sender window:
            # B can take over and observe absence before A sends anything.
            sender_paused = asyncio.Event()
            release_sender = asyncio.Event()

            async def delayed_sender():
                sender_paused.set()
                await release_sender.wait()
                return await provider.create(identity)

            create_task = asyncio.create_task(delayed_sender())
            await asyncio.wait_for(sender_paused.wait(), timeout=2)

            # Fence A and let B take over while A has not yet sent the request.
            await self.connection.execute(
                """
                UPDATE public.grox_orders
                SET lease_expires_at = NOW() - INTERVAL '1 second'
                WHERE order_id = $1
                """,
                self.order_id,
            )
            generation_b = await claim_order_lease(
                worker_b, order_id=self.order_id, owner_id=self.owner_b
            )
            self.assertEqual(generation_b, generation_a + 1)

            with self.assertRaises(OperationLeaseLost):
                await record_operation_observation(
                    worker_a,
                    order_id=self.order_id,
                    operation_key=key,
                    expected_state="SUBMISSION_POSSIBLE",
                    observation_state="OUTCOME_UNKNOWN",
                    evidence={"stale_worker": True},
                    owner_id=self.owner_a,
                    generation=generation_a,
                )

            first_lookup = await provider.lookup(identity["service_name"])
            self.assertIsNone(first_lookup)
            # Persist ambiguity under B's live fence. A negative lookup does
            # not prove that the paused predecessor cannot send later.
            marked_unknown = await record_operation_observation(
                worker_b,
                order_id=self.order_id,
                operation_key=key,
                expected_state="SUBMISSION_POSSIBLE",
                observation_state="OUTCOME_UNKNOWN",
                evidence={
                    "lookup": "not_found",
                    "predecessor_sender_quiesced": False,
                },
                owner_id=self.owner_b,
                generation=generation_b,
            )
            self.assertEqual(marked_unknown.operation.state, "OUTCOME_UNKNOWN")

            # A negative lookup cannot authorize another create while the
            # predecessor may still send its already-authorized request.
            retry_authorization = await authorize_operation_submission(
                worker_b,
                order_id=self.order_id,
                operation_key=key,
                owner_id=self.owner_b,
                generation=generation_b,
            )
            self.assertIsNone(retry_authorization)
            self.assertEqual(provider.create_calls, 0)

            # A resumes after B's negative lookup and sends the original
            # request. B must reconcile it rather than submit a duplicate.
            release_sender.set()
            provider.finish.set()
            created = await asyncio.wait_for(create_task, timeout=2)
            self.assertEqual(provider.create_calls, 1)
            self.assertEqual(created["service_id"], "srv_late_sender")

            # A late provider response does not restore A's database authority.
            with self.assertRaises(OperationLeaseLost):
                await record_operation_observation(
                    worker_a,
                    order_id=self.order_id,
                    operation_key=key,
                    expected_state="OUTCOME_UNKNOWN",
                    observation_state="CONFIRMED",
                    evidence=created,
                    owner_id=self.owner_a,
                    generation=generation_a,
                )

            reconciled = await provider.lookup(identity["service_name"])
            self.assertEqual(reconciled, created)

            confirmed = await record_operation_observation(
                worker_b,
                order_id=self.order_id,
                operation_key=key,
                expected_state="OUTCOME_UNKNOWN",
                observation_state="CONFIRMED",
                evidence=reconciled,
                owner_id=self.owner_b,
                generation=generation_b,
            )
            self.assertEqual(confirmed.operation.state, "CONFIRMED")
            self.assertEqual(confirmed.operation.attempt_count, 1)
            self.assertEqual(provider.create_calls, 1)
        finally:
            provider.finish.set()
            if create_task is not None:
                await asyncio.gather(create_task, return_exceptions=True)
            await worker_a.close()
            await worker_b.close()


    async def test_renewal_rejects_lease_that_expires_during_row_lock_wait(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        worker = await asyncpg.connect(DATABASE_URL)
        monitor = await asyncpg.connect(DATABASE_URL)
        task = None
        try:
            async with self.connection.transaction():
                await self.connection.fetchrow(
                    "SELECT order_id FROM public.grox_orders WHERE order_id = $1 FOR UPDATE",
                    self.order_id,
                )
                await self.connection.execute(
                    """
                    UPDATE public.grox_orders
                    SET lease_expires_at = clock_timestamp() + INTERVAL '400 milliseconds'
                    WHERE order_id = $1
                    """,
                    self.order_id,
                )
                worker_pid = await worker.fetchval("SELECT pg_backend_pid()")
                task = asyncio.create_task(
                    renew_order_lease(
                        worker,
                        order_id=self.order_id,
                        owner_id=self.owner_a,
                        generation=generation,
                    )
                )
                waiting_for_lock = False
                for _ in range(200):
                    waiting_for_lock = await monitor.fetchval(
                        """
                        SELECT wait_event_type = 'Lock'
                        FROM pg_stat_activity
                        WHERE pid = $1
                        """,
                        worker_pid,
                    ) or False
                    if waiting_for_lock:
                        break
                    await asyncio.sleep(0.01)
                self.assertTrue(waiting_for_lock, "renewal query did not reach the row-lock wait")
                await asyncio.sleep(0.5)

            self.assertFalse(await asyncio.wait_for(task, timeout=5))
            row = await monitor.fetchrow(
                "SELECT lease_expires_at <= clock_timestamp() AS expired FROM public.grox_orders WHERE order_id = $1",
                self.order_id,
            )
            self.assertTrue(row["expired"])
        finally:
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await worker.close()
            await monitor.close()


    async def test_provider_authorization_rejects_lease_that_expires_during_row_lock_wait(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        operation_key = "render_create:lock-wait-expiry"
        await ensure_operation_planned(
            self.connection,
            order_id=self.order_id,
            operation_key=operation_key,
            provider="render",
            operation_kind="create_service",
            provider_identity={"service_name": "grox-lock-wait-expiry"},
            fingerprint_version="sha256-json-v1",
            request_fingerprint="sha256:lock-wait-expiry",
            owner_id=self.owner_a,
            generation=generation,
        )
        worker = await asyncpg.connect(DATABASE_URL)
        monitor = await asyncpg.connect(DATABASE_URL)
        task = None
        try:
            async with self.connection.transaction():
                await self.connection.fetchrow(
                    "SELECT order_id FROM public.grox_orders WHERE order_id = $1 FOR UPDATE",
                    self.order_id,
                )
                await self.connection.execute(
                    """
                    UPDATE public.grox_orders
                    SET lease_expires_at = clock_timestamp() + INTERVAL '400 milliseconds'
                    WHERE order_id = $1
                    """,
                    self.order_id,
                )
                worker_pid = await worker.fetchval("SELECT pg_backend_pid()")
                task = asyncio.create_task(
                    authorize_operation_submission(
                        worker,
                        order_id=self.order_id,
                        operation_key=operation_key,
                        owner_id=self.owner_a,
                        generation=generation,
                    )
                )
                waiting_for_lock = False
                for _ in range(200):
                    waiting_for_lock = await monitor.fetchval(
                        """
                        SELECT wait_event_type = 'Lock'
                        FROM pg_stat_activity
                        WHERE pid = $1
                        """,
                        worker_pid,
                    ) or False
                    if waiting_for_lock:
                        break
                    await asyncio.sleep(0.01)
                self.assertTrue(waiting_for_lock, "authorization query did not reach the row-lock wait")
                await asyncio.sleep(0.5)

            with self.assertRaises(OperationLeaseLost):
                await asyncio.wait_for(task, timeout=5)
            state = await monitor.fetchval(
                "SELECT state FROM public.grox_order_operations WHERE order_id = $1 AND operation_key = $2",
                self.order_id,
                operation_key,
            )
            self.assertEqual(state, "PLANNED")
        finally:
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await worker.close()
            await monitor.close()


if __name__ == "__main__":
    unittest.main()
