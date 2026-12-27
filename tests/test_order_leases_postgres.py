"""Real PostgreSQL concurrency tests for fenced order leases.

Set GROX_TEST_DATABASE_URL to a disposable PostgreSQL database. The suite
creates only its own uniquely identified rows and never targets Neon.
"""
from __future__ import annotations

import asyncio
import ast
import hashlib
import os
import unittest
import uuid
import json
from dataclasses import dataclass
from types import SimpleNamespace
from pathlib import Path

try:
    import asyncpg
except ImportError:  # PostgreSQL integration dependency is optional for unit-test jobs.
    asyncpg = None

from order_lease_context import OrderLeaseContext
from order_lease_persistence import OrderLeaseOwnershipLost
from discord_token_reservations import (
    release_discord_token_under_lease,
    reserve_discord_token_under_lease,
)
from order_operation_ledger import (
    OperationIdentityConflict,
    OperationLeaseLost,
    OperationOutcome,
    OperationStateConflict,
    authorize_operation_submission,
    ensure_operation_planned,
    record_operation_observation,
)
from order_snapshot_persistence import (
    LegacySnapshotWriteResult,
    persist_legacy_order_snapshot,
)
from order_leases import (
    UnresolvedOrderOperations,
    claim_order_lease,
    finalize_order_lease,
    release_order_lease,
    renew_order_lease,
    save_active_order_snapshot,
)


def valid_discord_application_id(order_id: int, offset: int = 0) -> str:
    """Return a deterministic, valid-length snowflake-shaped test identifier."""
    return str(100_000_000_000_000_000 + (order_id % 10_000_000_000_000_000) + offset)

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
TOKEN_RESERVATION_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "2026-12-21-token-reservation-order-uniqueness.sql"
).read_text(encoding="utf-8")
LEDGER_BOUNDS_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "2026-12-26-order-operation-ledger-json-bounds.sql"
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
        await self.connection.execute(MIGRATION)
        await self.connection.execute(OPERATION_LEDGER_MIGRATION)
        await self.connection.execute(LEDGER_BOUNDS_MIGRATION)
        # The owner-run bounds migration must be safe to re-apply.
        await self.connection.execute(LEDGER_BOUNDS_MIGRATION)
        await self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS public.grox_discord_token_reservations (
                token_fingerprint TEXT PRIMARY KEY,
                order_id BIGINT NOT NULL,
                bot_id TEXT
            )
            """
        )
        await self.connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS
                grox_discord_token_reservations_bot_id_key
            ON public.grox_discord_token_reservations (bot_id)
            WHERE bot_id IS NOT NULL
            """
        )
        await self.connection.execute(TOKEN_RESERVATION_MIGRATION)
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

    async def test_ledger_rechecks_lease_after_parent_row_lock_wait(self):
        generation = await claim_order_lease(
            self.connection,
            order_id=self.order_id,
            owner_id=self.owner_a,
            lease_seconds=30,
        )
        self.assertIsNotNone(generation)
        blocker = await asyncpg.connect(DATABASE_URL)
        transaction = blocker.transaction()
        await transaction.start()
        pending = None
        transaction_finished = False
        try:
            await blocker.fetchval(
                "SELECT order_id FROM public.grox_orders WHERE order_id = $1 FOR UPDATE",
                self.order_id,
            )
            # Expire the lease while holding the row lock. The Ledger request
            # must wait, then recheck wall-clock expiry after acquiring it.
            await blocker.execute(
                """
                UPDATE public.grox_orders
                SET lease_expires_at = clock_timestamp() - INTERVAL '1 second'
                WHERE order_id = $1
                """,
                self.order_id,
            )
            pending = asyncio.create_task(
                ensure_operation_planned(
                    self.connection,
                    order_id=self.order_id,
                    operation_key="github_publish:lease-expired-during-lock-wait",
                    provider="github",
                    operation_kind="publish_repository",
                    provider_identity={"repository": "owner/lock-wait", "branch": "main"},
                    fingerprint_version="sha256-json-v1",
                    request_fingerprint="sha256:lock-wait",
                    owner_id=self.owner_a,
                    generation=generation,
                )
            )
            await asyncio.sleep(0.05)
            self.assertFalse(pending.done(), "ledger call should wait for the parent-row lock")
            await transaction.commit()
            transaction_finished = True

            with self.assertRaises(OperationLeaseLost):
                await asyncio.wait_for(pending, timeout=2)
            count = await self.connection.fetchval(
                """
                SELECT COUNT(*) FROM public.grox_order_operations
                WHERE order_id = $1
                  AND operation_key = 'github_publish:lease-expired-during-lock-wait'
                """,
                self.order_id,
            )
            self.assertEqual(count, 0)
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            if not transaction_finished:
                await transaction.rollback()
            await blocker.close()

    async def test_operation_ledger_jsonb_size_constraints_reject_oversized_identity(self):
        constraints = await self.connection.fetch(
            """
            SELECT conname, convalidated
            FROM pg_constraint
            WHERE conrelid IN (
                'public.grox_order_operations'::regclass,
                'public.grox_order_operation_observations'::regclass
            )
              AND conname IN (
                'grox_order_operations_provider_identity_size_check',
                'grox_order_operations_result_size_check',
                'grox_order_operation_observations_evidence_size_check'
              )
            """
        )
        self.assertEqual(
            {row["conname"] for row in constraints},
            {
                "grox_order_operations_provider_identity_size_check",
                "grox_order_operations_result_size_check",
                "grox_order_operation_observations_evidence_size_check",
            },
        )
        self.assertTrue(all(row["convalidated"] for row in constraints))

        oversized_identity = json.dumps(
            {"payload": "x" * 17000}, separators=(",", ":")
        )
        with self.assertRaises(asyncpg.CheckViolationError):
            await self.connection.execute(
                """
                INSERT INTO public.grox_order_operations (
                    operation_id, order_id, operation_key, provider,
                    operation_kind, state, provider_identity,
                    fingerprint_version, request_fingerprint,
                    last_owner_generation
                )
                VALUES (
                    $1, $2, $3, 'github', 'publish_project', 'PLANNED',
                    $4::jsonb, 'v1', 'sha256:test', 1
                )
                """,
                uuid.uuid4(),
                self.order_id,
                f"oversized-identity-{self.order_id}",
                oversized_identity,
            )

        oversized_json = json.dumps(
            {"payload": "x" * 17000}, separators=(",", ":")
        )
        with self.assertRaises(asyncpg.CheckViolationError):
            await self.connection.execute(
                """
                INSERT INTO public.grox_order_operations (
                    operation_id, order_id, operation_key, provider,
                    operation_kind, state, provider_identity,
                    fingerprint_version, request_fingerprint, result,
                    last_owner_generation, attempt_count,
                    submission_possible_at, confirmed_at
                )
                VALUES (
                    $1, $2, $3, 'github', 'publish_project', 'CONFIRMED',
                    '{}'::jsonb, 'v1', 'sha256:result', $4::jsonb,
                    1, 1, clock_timestamp(), clock_timestamp()
                )
                """,
                uuid.uuid4(),
                self.order_id,
                f"oversized-result-{self.order_id}",
                oversized_json,
            )

        evidence_operation_id = uuid.uuid4()
        await self.connection.execute(
            """
            INSERT INTO public.grox_order_operations (
                operation_id, order_id, operation_key, provider,
                operation_kind, state, provider_identity,
                fingerprint_version, request_fingerprint,
                last_owner_generation, attempt_count, submission_possible_at
            )
            VALUES (
                $1, $2, $3, 'github', 'publish_project', 'SUBMISSION_POSSIBLE',
                '{}'::jsonb, 'v1', 'sha256:evidence', 1, 1, clock_timestamp()
            )
            """,
            evidence_operation_id,
            self.order_id,
            f"oversized-evidence-{self.order_id}",
        )
        with self.assertRaises(asyncpg.CheckViolationError):
            await self.connection.execute(
                """
                INSERT INTO public.grox_order_operation_observations (
                    observation_id, operation_id, from_state, to_state,
                    evidence, owner_generation
                )
                VALUES (
                    $1, $2, 'SUBMISSION_POSSIBLE', 'OUTCOME_UNKNOWN',
                    $3::jsonb, 1
                )
                """,
                uuid.uuid4(),
                evidence_operation_id,
                oversized_json,
            )

    async def test_bounds_migration_rejects_same_name_wrong_definition(self):
        cases = (
            (
                "public.grox_order_operations",
                "grox_order_operations_provider_identity_size_check",
                "provider_identity",
            ),
            (
                "public.grox_order_operations",
                "grox_order_operations_result_size_check",
                "result",
            ),
            (
                "public.grox_order_operation_observations",
                "grox_order_operation_observations_evidence_size_check",
                "evidence",
            ),
        )
        for table_name, constraint_name, column_name in cases:
            with self.subTest(constraint=constraint_name):
                await self.connection.execute(
                    f"ALTER TABLE {table_name} DROP CONSTRAINT {constraint_name}"
                )
                await self.connection.execute(
                    f"""
                    ALTER TABLE {table_name}
                    ADD CONSTRAINT {constraint_name}
                    CHECK (octet_length({column_name}::text) <= 1)
                    NOT VALID
                    """
                )
                with self.assertRaises(asyncpg.PostgresError):
                    await self.connection.execute(LEDGER_BOUNDS_MIGRATION)

                # The migration owns an explicit transaction. A deliberate
                # exception aborts it, so roll back before repairing the
                # fixture and rerunning the owner-run migration.
                if self.connection.is_in_transaction():
                    await self.connection.execute("ROLLBACK")

                # Restore the intended definition even when the migration
                # correctly rejects the conflicting same-name constraint.
                await self.connection.execute(
                    f"ALTER TABLE {table_name} DROP CONSTRAINT {constraint_name}"
                )
                await self.connection.execute(LEDGER_BOUNDS_MIGRATION)

        validated = await self.connection.fetchval(
            """
            SELECT bool_and(convalidated)
            FROM pg_constraint
            WHERE conname IN (
                'grox_order_operations_provider_identity_size_check',
                'grox_order_operations_result_size_check',
                'grox_order_operation_observations_evidence_size_check'
            )
            """
        )
        self.assertTrue(validated)

    async def test_token_reservation_migration_rejects_same_name_wrong_index(self):
        await self.connection.execute(
            """
            DROP INDEX public.grox_discord_token_reservations_order_id_key
            """
        )
        await self.connection.execute(
            """
            CREATE INDEX grox_discord_token_reservations_order_id_key
            ON public.grox_discord_token_reservations (order_id)
            """
        )
        with self.assertRaises(asyncpg.PostgresError):
            await self.connection.execute(TOKEN_RESERVATION_MIGRATION)

        if self.connection.is_in_transaction():
            await self.connection.execute("ROLLBACK")

        await self.connection.execute(
            "DROP INDEX public.grox_discord_token_reservations_order_id_key"
        )
        await self.connection.execute(TOKEN_RESERVATION_MIGRATION)
        # Reapplying the migration with the correct index must be harmless.
        await self.connection.execute(TOKEN_RESERVATION_MIGRATION)
        valid = await self.connection.fetchval(
            """
            SELECT indisunique AND indisvalid AND indisready
                   AND indpred IS NULL AND indnkeyatts = 1 AND indnatts = 1
                   AND indkey[0] = (
                       SELECT attnum FROM pg_attribute
                       WHERE attrelid = indrelid
                         AND attname = 'order_id'
                         AND NOT attisdropped
                   )
            FROM pg_index
            WHERE indexrelid =
                'public.grox_discord_token_reservations_order_id_key'::regclass
            """
        )
        self.assertTrue(valid)


    async def test_two_connections_racing_different_tokens_for_one_order_reserve_once(self):
        second = await asyncpg.connect(DATABASE_URL)
        try:
            async def reserve(connection, fingerprint, bot_id):
                return await connection.fetchval(
                    """
                    INSERT INTO public.grox_discord_token_reservations
                        (token_fingerprint, order_id, bot_id)
                    VALUES ($1, $2, $3)
                    ON CONFLICT DO NOTHING
                    RETURNING token_fingerprint
                    """,
                    fingerprint,
                    self.order_id,
                    bot_id,
                )

            results = await asyncio.gather(
                reserve(self.connection, f"fingerprint-a-{self.order_id}", f"{self.order_id + 100}"),
                reserve(second, f"fingerprint-b-{self.order_id}", f"{self.order_id + 101}"),
            )
            self.assertEqual(sum(value is not None for value in results), 1)
            rows = await self.connection.fetch(
                "SELECT token_fingerprint FROM public.grox_discord_token_reservations WHERE order_id = $1",
                self.order_id,
            )
            self.assertEqual(len(rows), 1)
        finally:
            await second.close()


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

    async def test_startup_recovery_preserves_malformed_lease_rows(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        initialize = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "initialize_database"
        )
        statements = [
            node.value
            for node in ast.walk(initialize)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and "UPDATE grox_orders" in node.value
            and "SET status = 'INTERRUPTED'" in node.value
        ]
        self.assertEqual(len(statements), 1)
        startup_recovery_sql = statements[0]

        malformed_rows = (
            # A generation-zero, unowned legacy row is not proof of a crashed
            # lease-aware worker and must remain available for manual review.
            (None, 0, None),
            (self.owner_a, 1, None),
            (None, 1, "NOW() + INTERVAL '1 hour'"),
        )
        for owner, generation, expiry_expression in malformed_rows:
            with self.subTest(owner_present=owner is not None, generation=generation):
                await self.connection.execute(
                    "UPDATE public.grox_orders SET status='IN_PROGRESS', "
                    "payload='{}'::jsonb, lease_owner=$2, lease_generation=$3, "
                    "lease_expires_at=NULL WHERE order_id=$1",
                    self.order_id,
                    owner,
                    generation,
                )
                if expiry_expression is not None:
                    await self.connection.execute(
                        "UPDATE public.grox_orders SET lease_expires_at="
                        + expiry_expression
                        + " WHERE order_id=$1",
                        self.order_id,
                    )

                await self.connection.execute(startup_recovery_sql)
                row = await self.connection.fetchrow(
                    "SELECT status, lease_owner, lease_generation, lease_expires_at "
                    "FROM public.grox_orders WHERE order_id=$1",
                    self.order_id,
                )
                self.assertEqual(row["status"], "IN_PROGRESS")
                self.assertEqual(row["lease_owner"], owner)
                self.assertEqual(row["lease_generation"], generation)
                if expiry_expression is None:
                    self.assertIsNone(row["lease_expires_at"])
                else:
                    self.assertIsNotNone(row["lease_expires_at"])

    async def _wait_for_backend_lock_wait(self, observer, backend_pid):
        for _ in range(300):
            waiting = await observer.fetchval(
                """
                SELECT wait_event_type = 'Lock'
                FROM pg_stat_activity
                WHERE pid = $1
                """,
                backend_pid,
            )
            if waiting:
                return
            await asyncio.sleep(0.01)
        self.fail(f"backend {backend_pid} did not enter a PostgreSQL lock wait")

    async def test_finalize_rechecks_lease_expiry_after_waiting_for_row_lock(self):
        holder = await asyncpg.connect(DATABASE_URL)
        observer = await asyncpg.connect(DATABASE_URL)
        lock_tx = holder.transaction()
        lock_tx_started = False
        task = None
        try:
            generation = await claim_order_lease(
                self.connection,
                order_id=self.order_id,
                owner_id=self.owner_a,
            )
            backend_pid = await self.connection.fetchval("SELECT pg_backend_pid()")
            await lock_tx.start()
            lock_tx_started = True
            await holder.fetchrow(
                "SELECT order_id FROM public.grox_orders WHERE order_id=$1 FOR UPDATE",
                self.order_id,
            )
            task = asyncio.create_task(
                finalize_order_lease(
                    self.connection,
                    order_id=self.order_id,
                    status="COMPLETED",
                    payload='{"status":"COMPLETED"}',
                    owner_id=self.owner_a,
                    generation=generation,
                )
            )
            await self._wait_for_backend_lock_wait(observer, backend_pid)
            await holder.execute(
                """
                UPDATE public.grox_orders
                SET lease_expires_at = clock_timestamp() - INTERVAL '1 second'
                WHERE order_id = $1
                """,
                self.order_id,
            )
            await lock_tx.commit()
            lock_tx_started = False
            self.assertFalse(await asyncio.wait_for(task, timeout=5))
            row = await observer.fetchrow(
                "SELECT status, lease_owner, lease_generation FROM public.grox_orders WHERE order_id=$1",
                self.order_id,
            )
            self.assertEqual(row["status"], "WAITING_TZ")
            self.assertEqual(row["lease_owner"], self.owner_a)
            self.assertEqual(row["lease_generation"], generation)
        finally:
            if lock_tx_started:
                await lock_tx.rollback()
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await observer.close()
            await holder.close()

    async def test_ledger_rechecks_lease_expiry_after_waiting_for_parent_lock(self):
        holder = await asyncpg.connect(DATABASE_URL)
        observer = await asyncpg.connect(DATABASE_URL)
        lock_tx = holder.transaction()
        lock_tx_started = False
        task = None
        try:
            generation = await claim_order_lease(
                self.connection,
                order_id=self.order_id,
                owner_id=self.owner_a,
            )
            backend_pid = await self.connection.fetchval("SELECT pg_backend_pid()")
            await lock_tx.start()
            lock_tx_started = True
            await holder.fetchrow(
                "SELECT order_id FROM public.grox_orders WHERE order_id=$1 FOR UPDATE",
                self.order_id,
            )
            task = asyncio.create_task(
                ensure_operation_planned(
                    self.connection,
                    order_id=self.order_id,
                    operation_key="github-publish",
                    provider="github",
                    operation_kind="publish",
                    provider_identity={"repository": "owner/repo", "branch": "grox/test"},
                    fingerprint_version="v1",
                    request_fingerprint="sha256:test-fingerprint",
                    owner_id=self.owner_a,
                    generation=generation,
                )
            )
            await self._wait_for_backend_lock_wait(observer, backend_pid)
            await holder.execute(
                """
                UPDATE public.grox_orders
                SET lease_expires_at = clock_timestamp() - INTERVAL '1 second'
                WHERE order_id = $1
                """,
                self.order_id,
            )
            await lock_tx.commit()
            lock_tx_started = False
            with self.assertRaises(OperationLeaseLost): 
                await asyncio.wait_for(task, timeout=5)
            count = await observer.fetchval(
                "SELECT COUNT(*) FROM public.grox_order_operations WHERE order_id=$1",
                self.order_id,
            )
            self.assertEqual(count, 0)
        finally:
            if lock_tx_started:
                await lock_tx.rollback()
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await observer.close()
            await holder.close()

    async def _operation_kwargs(self, generation):
        return dict(
            order_id=self.order_id,
            operation_key="github_publish:finalize-race",
            provider="github",
            operation_kind="publish",
            provider_identity={"repository": "owner/repo", "branch": "grox/finalize-race"},
            fingerprint_version="sha256-json-v1",
            request_fingerprint="sha256:finalize-race",
            owner_id=self.owner_a,
            generation=generation,
        )

    async def test_finalization_rejects_repeatable_read_outer_transaction(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        tx = self.connection.transaction(isolation="repeatable_read")
        await tx.start()
        try:
            with self.assertRaisesRegex(RuntimeError, "requires READ COMMITTED"):
                await finalize_order_lease(
                    self.connection,
                    order_id=self.order_id,
                    status="COMPLETED",
                    payload='{"status":"COMPLETED"}',
                    owner_id=self.owner_a,
                    generation=generation,
                )
        finally:
            await tx.rollback()
        self.assertEqual(
            await self.connection.fetchval(
                "SELECT status FROM public.grox_orders WHERE order_id=$1",
                self.order_id,
            ),
            "WAITING_TZ",
        )

    async def test_finalize_refuses_unresolved_provider_operation(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        kwargs = await self._operation_kwargs(generation)
        planned = await ensure_operation_planned(self.connection, **kwargs)
        authorized = await authorize_operation_submission(
            self.connection,
            order_id=self.order_id,
            operation_key=kwargs["operation_key"],
            owner_id=self.owner_a,
            generation=generation,
        )
        self.assertIsNotNone(authorized)
        with self.assertRaises(UnresolvedOrderOperations):
            await finalize_order_lease(
            self.connection,
            order_id=self.order_id,
            status="COMPLETED",
            payload='{"status":"COMPLETED"}',
            owner_id=self.owner_a,
            generation=generation,
        )

        self.assertEqual(
            await self.connection.fetchval(
                "SELECT status FROM public.grox_orders WHERE order_id=$1",
                self.order_id,
            ),
            "WAITING_TZ",
        )
        unknown = await record_operation_observation(
            self.connection,
            order_id=self.order_id,
            operation_key=kwargs["operation_key"],
            expected_state="SUBMISSION_POSSIBLE",
            observation_state="OUTCOME_UNKNOWN",
            evidence={"provider_lookup": "inconclusive"},
            owner_id=self.owner_a,
            generation=generation,
        )
        self.assertEqual(unknown.operation.state, "OUTCOME_UNKNOWN")
        with self.assertRaises(UnresolvedOrderOperations):
            await finalize_order_lease(
            self.connection,
            order_id=self.order_id,
            status="COMPLETED",
            payload='{"status":"COMPLETED"}',
            owner_id=self.owner_a,
            generation=generation,
        )

        resolved = await record_operation_observation(
            self.connection,
            order_id=self.order_id,
            operation_key=kwargs["operation_key"],
            expected_state="OUTCOME_UNKNOWN",
            observation_state="CONFIRMED",
            evidence={"provider_id": "commit-verified", "verified": True},
            owner_id=self.owner_a,
            generation=generation,
        )
        self.assertEqual(resolved.operation.state, "CONFIRMED")
        self.assertTrue(
            await finalize_order_lease(
                self.connection,
                order_id=self.order_id,
                status="COMPLETED",
                payload='{"status":"COMPLETED"}',
                owner_id=self.owner_a,
                generation=generation,
            )
        )

    async def test_ledger_commit_before_waiting_finalizer_is_observed(self):
        worker = await asyncpg.connect(DATABASE_URL)
        finalizer_connection = await asyncpg.connect(DATABASE_URL)
        observer = await asyncpg.connect(DATABASE_URL)
        tx = worker.transaction()
        tx_started = False
        finalizer_task = None
        try:
            generation = await claim_order_lease(
                self.connection, order_id=self.order_id, owner_id=self.owner_a
            )
            backend_pid = await finalizer_connection.fetchval("SELECT pg_backend_pid()")
            await tx.start()
            tx_started = True
            kwargs = await self._operation_kwargs(generation)
            await ensure_operation_planned(worker, **kwargs)
            await authorize_operation_submission(
                worker,
                order_id=self.order_id,
                operation_key=kwargs["operation_key"],
                owner_id=self.owner_a,
                generation=generation,
            )
            await record_operation_observation(
                worker,
                order_id=self.order_id,
                operation_key=kwargs["operation_key"],
                expected_state="SUBMISSION_POSSIBLE",
                observation_state="OUTCOME_UNKNOWN",
                evidence={"provider_lookup": "not_found_but_sender_live"},
                owner_id=self.owner_a,
                generation=generation,
            )
            # Nested ledger transactions have committed their savepoints,
            # while this outer transaction still owns the parent order lock.
            finalizer_task = asyncio.create_task(
                finalize_order_lease(
                    finalizer_connection,
                    order_id=self.order_id,
                    status="COMPLETED",
                    payload='{"status":"COMPLETED"}',
                    owner_id=self.owner_a,
                    generation=generation,
                )
            )
            await self._wait_for_backend_lock_wait(observer, backend_pid)
            await tx.commit()
            tx_started = False
            with self.assertRaises(UnresolvedOrderOperations):
                await asyncio.wait_for(finalizer_task, timeout=5)
            self.assertEqual(
                await observer.fetchval(
                    "SELECT status FROM public.grox_orders WHERE order_id=$1",
                    self.order_id,
                ),
                "WAITING_TZ",
            )
        finally:
            if tx_started:
                await tx.rollback()
            if finalizer_task is not None and not finalizer_task.done():
                finalizer_task.cancel()
                await asyncio.gather(finalizer_task, return_exceptions=True)
            await observer.close()
            await finalizer_connection.close()
            await worker.close()

    async def test_finalizer_commit_before_waiting_ledger_writer_rejects_writer(self):
        worker = await asyncpg.connect(DATABASE_URL)
        observer = await asyncpg.connect(DATABASE_URL)
        tx = self.connection.transaction()
        tx_started = False
        ledger_task = None
        try:
            generation = await claim_order_lease(
                self.connection, order_id=self.order_id, owner_id=self.owner_a
            )
            backend_pid = await worker.fetchval("SELECT pg_backend_pid()")
            await tx.start()
            tx_started = True
            finalized = await finalize_order_lease(
                self.connection,
                order_id=self.order_id,
                status="COMPLETED",
                payload='{"status":"COMPLETED"}',
                owner_id=self.owner_a,
                generation=generation,
            )
            self.assertTrue(finalized)
            kwargs = await self._operation_kwargs(generation)
            ledger_task = asyncio.create_task(ensure_operation_planned(worker, **kwargs))
            await self._wait_for_backend_lock_wait(observer, backend_pid)
            await tx.commit()
            tx_started = False
            with self.assertRaises(OperationLeaseLost):
                await asyncio.wait_for(ledger_task, timeout=5)
            self.assertEqual(
                await observer.fetchval(
                    "SELECT status FROM public.grox_orders WHERE order_id=$1",
                    self.order_id,
                ),
                "COMPLETED",
            )
            self.assertEqual(
                await observer.fetchval(
                    "SELECT COUNT(*) FROM public.grox_order_operations WHERE order_id=$1",
                    self.order_id,
                ),
                0,
            )
        finally:
            if tx_started:
                await tx.rollback()
            if ledger_task is not None and not ledger_task.done():
                ledger_task.cancel()
                await asyncio.gather(ledger_task, return_exceptions=True)
            await observer.close()
            await worker.close()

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

            # Execute the exact recovery statement extracted from the real
            # initialize_database() implementation, not a copied SQL contract.
            source_path = Path(__file__).resolve().parents[1] / "main.py"
            tree = ast.parse(source_path.read_text(encoding="utf-8"))
            initialize = next(
                node for node in tree.body
                if isinstance(node, ast.AsyncFunctionDef)
                and node.name == "initialize_database"
            )
            statements = [
                node.value
                for node in ast.walk(initialize)
                if isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and "UPDATE grox_orders" in node.value
                and "SET status = 'INTERRUPTED'" in node.value
            ]
            self.assertEqual(len(statements), 1)
            result = await self.connection.execute(statements[0])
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

    async def test_operation_ledger_observations_must_match_state_transition(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        key = "github_publish:observation-guard"
        planned = await ensure_operation_planned(
            self.connection,
            order_id=self.order_id,
            operation_key=key,
            provider="github",
            operation_kind="publish_repository",
            provider_identity={"repository": "owner/observation-guard"},
            fingerprint_version="sha256-json-v1",
            request_fingerprint="sha256:observation-guard",
            owner_id=self.owner_a,
            generation=generation,
        )
        await authorize_operation_submission(
            self.connection,
            order_id=self.order_id,
            operation_key=key,
            owner_id=self.owner_a,
            generation=generation,
        )

        with self.assertRaises(asyncpg.PostgresError):
            await self.connection.execute(
                """
                INSERT INTO public.grox_order_operation_observations (
                    observation_id, operation_id, from_state, to_state,
                    evidence, owner_generation
                ) VALUES ($1, $2, 'OUTCOME_UNKNOWN', 'CONFIRMED', '{}'::jsonb, $3)
                """,
                uuid.uuid4(), planned.operation.operation_id, generation,
            )

        with self.assertRaises(asyncpg.PostgresError):
            await self.connection.execute(
                """
                UPDATE public.grox_order_operations
                SET state = 'OUTCOME_UNKNOWN', result = '{}'::jsonb
                WHERE operation_id = $1
                """,
                planned.operation.operation_id,
            )

        with self.assertRaises(asyncpg.PostgresError):
            async with self.connection.transaction():
                await self.connection.execute(
                    """
                    INSERT INTO public.grox_order_operation_observations (
                        observation_id, operation_id, from_state, to_state,
                        evidence, owner_generation
                    ) VALUES ($1, $2, 'SUBMISSION_POSSIBLE', 'OUTCOME_UNKNOWN',
                              '{"lookup":"not_found"}'::jsonb, $3)
                    """,
                    uuid.uuid4(), planned.operation.operation_id, generation,
                )

        state = await self.connection.fetchval(
            "SELECT state FROM public.grox_order_operations WHERE operation_id = $1",
            planned.operation.operation_id,
        )
        observation_count = await self.connection.fetchval(
            "SELECT COUNT(*) FROM public.grox_order_operation_observations WHERE operation_id = $1",
            planned.operation.operation_id,
        )
        self.assertEqual(state, "SUBMISSION_POSSIBLE")
        self.assertEqual(observation_count, 0)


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

            # Even after recording a negative lookup, a successor cannot
            # authorize another create while the predecessor may still send.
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

            # The late provider response does not restore A's database
            # authority. Only the current owner may record confirmation.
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


    async def test_token_reservation_requires_the_exact_live_lease(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        self.assertEqual(generation, 1)
        lease = SimpleNamespace(
            order_id=self.order_id, owner_id=self.owner_a, generation=generation
        )
        token = "discord-token-for-live-lease-" + ("x" * 30)

        reserved, fingerprint = await reserve_discord_token_under_lease(
            self.connection,
            order_id=self.order_id,
            token=token,
            bot_id=valid_discord_application_id(self.order_id, 100),
            lease_context=lease,
        )
        self.assertTrue(reserved)
        self.assertEqual(
            fingerprint,
            hashlib.sha256(token.encode("utf-8")).hexdigest(),
        )
        count = await self.connection.fetchval(
            "SELECT count(*) FROM public.grox_discord_token_reservations WHERE order_id = $1",
            self.order_id,
        )
        self.assertEqual(count, 1)

    async def test_stale_generation_cannot_reserve_after_lease_takeover(self):
        generation_a = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        self.assertEqual(generation_a, 1)
        await self.connection.execute(
            """
            UPDATE public.grox_orders
            SET lease_expires_at = clock_timestamp() - INTERVAL '1 second'
            WHERE order_id = $1
            """,
            self.order_id,
        )
        generation_b = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_b
        )
        self.assertEqual(generation_b, 2)

        stale_lease = SimpleNamespace(
            order_id=self.order_id, owner_id=self.owner_a, generation=generation_a
        )
        with self.assertRaises(OrderLeaseOwnershipLost):
            await reserve_discord_token_under_lease(
                self.connection,
                order_id=self.order_id,
                token="discord-token-for-stale-lease-" + ("x" * 30),
                bot_id="123456789012345101",
                lease_context=stale_lease,
            )
        count = await self.connection.fetchval(
            "SELECT count(*) FROM public.grox_discord_token_reservations WHERE order_id = $1",
            self.order_id,
        )
        self.assertEqual(count, 0)

    async def test_reservation_rechecks_expiry_after_waiting_for_parent_row_lock(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        lease = SimpleNamespace(
            order_id=self.order_id, owner_id=self.owner_a, generation=generation
        )
        blocker = await asyncpg.connect(DATABASE_URL)
        transaction = blocker.transaction()
        await transaction.start()
        reservation_task = None
        transaction_finished = False
        try:
            await blocker.fetchval(
                """
                SELECT order_id
                FROM public.grox_orders
                WHERE order_id = $1
                FOR UPDATE
                """,
                self.order_id,
            )
            await blocker.execute(
                """
                UPDATE public.grox_orders
                SET lease_expires_at = clock_timestamp() - INTERVAL '1 second'
                WHERE order_id = $1
                """,
                self.order_id,
            )
            reservation_task = asyncio.create_task(
                reserve_discord_token_under_lease(
                    self.connection,
                    order_id=self.order_id,
                    token="discord-token-waited-for-lock-" + ("x" * 30),
                    bot_id=valid_discord_application_id(self.order_id, 103),
                    lease_context=lease,
                )
            )
            await asyncio.sleep(0.05)
            self.assertFalse(
                reservation_task.done(),
                "reservation must wait for the order row lock before checking lease expiry",
            )
            await transaction.commit()
            transaction_finished = True
            with self.assertRaises(OrderLeaseOwnershipLost):
                await asyncio.wait_for(reservation_task, timeout=2)
            count = await self.connection.fetchval(
                "SELECT count(*) FROM public.grox_discord_token_reservations WHERE order_id = $1",
                self.order_id,
            )
            self.assertEqual(count, 0)
        finally:
            if reservation_task is not None and not reservation_task.done():
                reservation_task.cancel()
                await asyncio.gather(reservation_task, return_exceptions=True)
            if not transaction_finished:
                await transaction.rollback()
            await blocker.close()

    async def test_expired_current_generation_cannot_reserve_token(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        await self.connection.execute(
            """
            UPDATE public.grox_orders
            SET lease_expires_at = clock_timestamp() - INTERVAL '1 second'
            WHERE order_id = $1
            """,
            self.order_id,
        )
        expired_lease = SimpleNamespace(
            order_id=self.order_id, owner_id=self.owner_a, generation=generation
        )
        with self.assertRaises(OrderLeaseOwnershipLost):
            await reserve_discord_token_under_lease(
                self.connection,
                order_id=self.order_id,
                token="discord-token-for-expired-lease-" + ("x" * 30),
                bot_id=valid_discord_application_id(self.order_id, 102),
                lease_context=expired_lease,
            )
        count = await self.connection.fetchval(
            "SELECT count(*) FROM public.grox_discord_token_reservations WHERE order_id = $1",
            self.order_id,
        )
        self.assertEqual(count, 0)

    async def test_existing_token_fingerprint_conflict_preserves_original_reservation(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        lease = SimpleNamespace(
            order_id=self.order_id, owner_id=self.owner_a, generation=generation
        )
        token = "discord-token-existing-fingerprint-" + ("x" * 30)
        fingerprint = hashlib.sha256(token.encode("utf-8")).hexdigest()
        other_order_id = self.order_id + 500
        other_bot_id = valid_discord_application_id(self.order_id, 600)
        await self.connection.execute(
            """
            INSERT INTO public.grox_discord_token_reservations
                (token_fingerprint, order_id, bot_id)
            VALUES ($1, $2, $3)
            """,
            fingerprint, other_order_id, other_bot_id,
        )
        try:
            reserved, returned_fingerprint = await reserve_discord_token_under_lease(
                self.connection,
                order_id=self.order_id,
                token=token,
                bot_id="123456789012345601",
                lease_context=lease,
            )
            self.assertFalse(reserved)
            self.assertEqual(returned_fingerprint, fingerprint)
            row = await self.connection.fetchrow(
                """
                SELECT order_id, bot_id
                FROM public.grox_discord_token_reservations
                WHERE token_fingerprint = $1
                """,
                fingerprint,
            )
            self.assertEqual(row["order_id"], other_order_id)
            self.assertEqual(row["bot_id"], other_bot_id)
        finally:
            await self.connection.execute(
                "DELETE FROM public.grox_discord_token_reservations WHERE token_fingerprint = $1",
                fingerprint,
            )

    async def test_existing_bot_identity_conflict_preserves_original_reservation(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        lease = SimpleNamespace(
            order_id=self.order_id, owner_id=self.owner_a, generation=generation
        )
        existing_token = "discord-token-existing-bot-" + ("x" * 30)
        existing_fingerprint = hashlib.sha256(existing_token.encode("utf-8")).hexdigest()
        other_order_id = self.order_id + 700
        bot_id = str(self.order_id + 800)
        await self.connection.execute(
            """
            INSERT INTO public.grox_discord_token_reservations
                (token_fingerprint, order_id, bot_id)
            VALUES ($1, $2, $3)
            """,
            existing_fingerprint, other_order_id, bot_id,
        )
        try:
            reserved, attempted_fingerprint = await reserve_discord_token_under_lease(
                self.connection,
                order_id=self.order_id,
                token="discord-token-different-for-same-bot-" + ("x" * 30),
                bot_id=bot_id,
                lease_context=lease,
            )
            self.assertFalse(reserved)
            row = await self.connection.fetchrow(
                """
                SELECT token_fingerprint, order_id, bot_id
                FROM public.grox_discord_token_reservations
                WHERE bot_id = $1
                """,
                bot_id,
            )
            self.assertEqual(row["token_fingerprint"], existing_fingerprint)
            self.assertEqual(row["order_id"], other_order_id)
            self.assertEqual(row["bot_id"], bot_id)
            self.assertNotEqual(row["token_fingerprint"], attempted_fingerprint)
        finally:
            await self.connection.execute(
                "DELETE FROM public.grox_discord_token_reservations WHERE token_fingerprint = $1",
                existing_fingerprint,
            )

    async def test_two_orders_racing_same_bot_identity_reserve_once(self):
        second = await asyncpg.connect(DATABASE_URL)
        second_order_id = self.order_id + 900
        second_owner = uuid.uuid4()
        try:
            await self.connection.execute(
                """
                INSERT INTO public.grox_orders
                    (order_id, discord_message_id, client_id, status, payload)
                VALUES ($1, $2, $3, 'WAITING_TZ', '{}'::jsonb)
                """,
                second_order_id,
                second_order_id + 1,
                second_order_id + 2,
            )
            first_generation, second_generation = await asyncio.gather(
                claim_order_lease(
                    self.connection, order_id=self.order_id, owner_id=self.owner_a
                ),
                claim_order_lease(
                    second, order_id=second_order_id, owner_id=second_owner
                ),
            )
            first_lease = SimpleNamespace(
                order_id=self.order_id,
                owner_id=self.owner_a,
                generation=first_generation,
            )
            second_lease = SimpleNamespace(
                order_id=second_order_id,
                owner_id=second_owner,
                generation=second_generation,
            )
            bot_id = str(self.order_id + 901)
            results = await asyncio.gather(
                reserve_discord_token_under_lease(
                    self.connection,
                    order_id=self.order_id,
                    token="discord-token-first-order-" + ("x" * 30),
                    bot_id=bot_id,
                    lease_context=first_lease,
                ),
                reserve_discord_token_under_lease(
                    second,
                    order_id=second_order_id,
                    token="discord-token-second-order-" + ("y" * 30),
                    bot_id=bot_id,
                    lease_context=second_lease,
                ),
            )
            self.assertEqual(sum(reserved for reserved, _ in results), 1)
            rows = await self.connection.fetch(
                """
                SELECT order_id, token_fingerprint
                FROM public.grox_discord_token_reservations
                WHERE bot_id = $1
                """,
                bot_id,
            )
            self.assertEqual(len(rows), 1)
            winning_index = next(
                index for index, (reserved, _) in enumerate(results) if reserved
            )
            expected_order_id = (
                self.order_id if winning_index == 0 else second_order_id
            )
            self.assertEqual(rows[0]["order_id"], expected_order_id)
        finally:
            await self.connection.execute(
                "DELETE FROM public.grox_discord_token_reservations WHERE order_id = $1",
                second_order_id,
            )
            await self.connection.execute(
                "DELETE FROM public.grox_orders WHERE order_id = $1",
                second_order_id,
            )
            await second.close()


    async def test_token_reservation_release_requires_exact_live_lease(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        lease = SimpleNamespace(
            order_id=self.order_id, owner_id=self.owner_a, generation=generation
        )
        token = "discord-token-release-live-" + ("x" * 30)
        reserved, _ = await reserve_discord_token_under_lease(
            self.connection,
            order_id=self.order_id,
            token=token,
            bot_id=valid_discord_application_id(self.order_id, 120),
            lease_context=lease,
        )
        self.assertTrue(reserved)
        released = await release_discord_token_under_lease(
            self.connection, order_id=self.order_id, token=token, lease_context=lease
        )
        self.assertTrue(released)
        self.assertFalse(await release_discord_token_under_lease(
            self.connection, order_id=self.order_id, token=token, lease_context=lease
        ))
        count = await self.connection.fetchval(
            "SELECT count(*) FROM public.grox_discord_token_reservations WHERE order_id = $1",
            self.order_id,
        )
        self.assertEqual(count, 0)

    async def test_stale_generation_cannot_release_token_after_lease_takeover(self):
        generation_a = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        lease_a = SimpleNamespace(
            order_id=self.order_id, owner_id=self.owner_a, generation=generation_a
        )
        token = "discord-token-stale-release-" + ("y" * 30)
        reserved, _ = await reserve_discord_token_under_lease(
            self.connection,
            order_id=self.order_id,
            token=token,
            bot_id=valid_discord_application_id(self.order_id, 121),
            lease_context=lease_a,
        )
        self.assertTrue(reserved)
        await self.connection.execute(
            """
            UPDATE public.grox_orders
            SET lease_expires_at = clock_timestamp() - INTERVAL '1 second'
            WHERE order_id = $1
            """,
            self.order_id,
        )
        generation_b = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_b
        )
        self.assertEqual(generation_b, generation_a + 1)
        with self.assertRaises(OrderLeaseOwnershipLost):
            await release_discord_token_under_lease(
                self.connection,
                order_id=self.order_id,
                token=token,
                lease_context=lease_a,
            )
        count = await self.connection.fetchval(
            "SELECT count(*) FROM public.grox_discord_token_reservations WHERE order_id = $1",
            self.order_id,
        )
        self.assertEqual(count, 1)

    async def test_release_rechecks_expiry_after_waiting_for_parent_row_lock(self):
        generation = await claim_order_lease(
            self.connection, order_id=self.order_id, owner_id=self.owner_a
        )
        lease = SimpleNamespace(
            order_id=self.order_id, owner_id=self.owner_a, generation=generation
        )
        token = "discord-token-release-lock-wait-" + ("z" * 30)
        reserved, _ = await reserve_discord_token_under_lease(
            self.connection,
            order_id=self.order_id,
            token=token,
            bot_id=valid_discord_application_id(self.order_id, 122),
            lease_context=lease,
        )
        self.assertTrue(reserved)
        blocker = await asyncpg.connect(DATABASE_URL)
        transaction = blocker.transaction()
        await transaction.start()
        release_task = None
        transaction_finished = False
        try:
            await blocker.fetchval(
                """
                SELECT order_id
                FROM public.grox_orders
                WHERE order_id = $1
                FOR UPDATE
                """,
                self.order_id,
            )
            await blocker.execute(
                """
                UPDATE public.grox_orders
                SET lease_expires_at = clock_timestamp() - INTERVAL '1 second'
                WHERE order_id = $1
                """,
                self.order_id,
            )
            release_task = asyncio.create_task(
                release_discord_token_under_lease(
                    self.connection,
                    order_id=self.order_id,
                    token=token,
                    lease_context=lease,
                )
            )
            await asyncio.sleep(0.05)
            self.assertFalse(
                release_task.done(),
                "release must wait for the order row lock before checking lease expiry",
            )
            await transaction.commit()
            transaction_finished = True
            with self.assertRaises(OrderLeaseOwnershipLost):
                await asyncio.wait_for(release_task, timeout=2)
            count = await self.connection.fetchval(
                "SELECT count(*) FROM public.grox_discord_token_reservations WHERE order_id = $1",
                self.order_id,
            )
            self.assertEqual(count, 1)
        finally:
            if release_task is not None and not release_task.done():
                release_task.cancel()
                await asyncio.gather(release_task, return_exceptions=True)
            if not transaction_finished:
                await transaction.rollback()
            await blocker.close()

if __name__ == "__main__":
    unittest.main()
