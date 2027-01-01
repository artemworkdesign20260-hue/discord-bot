import asyncio
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import asyncpg


DSN = os.environ.get("GROX_BROKER_TEST_DSN")
MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "20270101m_sandbox_broker_receipt_trust_registry.sql"
)
KEY_GUARD_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "20270101q_sandbox_broker_receipt_key_immutability.sql"
)


@unittest.skipUnless(DSN, "dedicated ephemeral PostgreSQL test service is not configured")
class SandboxBrokerReceiptTrustPostgresTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.connection = await asyncpg.connect(DSN)
        # Other PostgreSQL integration suites may provision the shared
        # cluster roles first. Make role setup idempotent before checking whether
        # this suite's receipt schema has already been installed.
        for role in (
            "sandbox_broker_api",
            "sandbox_broker_worker",
            "sandbox_broker_supervisor",
        ):
            role_exists = await self.connection.fetchval(
                "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = $1)",
                role,
            )
            if not role_exists:
                await self.connection.execute(f"CREATE ROLE {role} NOLOGIN")

        exists = await self.connection.fetchval(
            "SELECT to_regclass('public.sandbox_broker_receipt_keys') IS NOT NULL"
        )
        if not exists:
            await self.connection.execute(
                "CREATE TABLE IF NOT EXISTS public.sandbox_broker_jobs (job_id TEXT PRIMARY KEY)"
            )
            await self.connection.execute(MIGRATION.read_text(encoding="utf-8"))

        guard_exists = await self.connection.fetchval(
            """
            SELECT EXISTS (
                SELECT 1 FROM pg_catalog.pg_trigger
                WHERE tgname = 'sandbox_broker_receipt_keys_immutable'
                  AND NOT tgisinternal
            )
            """
        )
        if not guard_exists:
            await self.connection.execute(KEY_GUARD_MIGRATION.read_text(encoding="utf-8"))

        # Only the ephemeral test database owner disables the append-only
        # trigger for fixture reset. Production code has no such path.
        await self.connection.execute(
            "ALTER TABLE public.sandbox_broker_receipt_keys "
            "DISABLE TRIGGER sandbox_broker_receipt_keys_immutable"
        )
        await self.connection.execute(
            "ALTER TABLE public.sandbox_broker_receipt_keys "
            "DISABLE TRIGGER sandbox_broker_receipt_keys_no_truncate"
        )
        await self.connection.execute(
            "TRUNCATE TABLE public.sandbox_broker_receipt_nonces, "
            "public.sandbox_broker_receipt_keys"
        )
        await self.connection.execute(
            "ALTER TABLE public.sandbox_broker_receipt_keys "
            "ENABLE TRIGGER sandbox_broker_receipt_keys_immutable"
        )
        await self.connection.execute(
            "ALTER TABLE public.sandbox_broker_receipt_keys "
            "ENABLE TRIGGER sandbox_broker_receipt_keys_no_truncate"
        )
        now = datetime.now(timezone.utc)
        self.valid_until = now + timedelta(minutes=10)
        await self.connection.executemany(
            """
            INSERT INTO public.sandbox_broker_receipt_keys
                (purpose, issuer, key_id, public_key, not_before, not_after)
            VALUES ($1, $2, $3, $4, $5, $6)
            """,
            [
                ("worker-result", "worker-attempt-0002", "worker-key-01", b"w" * 32,
                 now - timedelta(minutes=1), self.valid_until),
                ("provider-cleanup", "cloud-provider", "provider-key-01", b"p" * 32,
                 now - timedelta(minutes=1), self.valid_until),
            ],
        )

    async def asyncTearDown(self):
        await self.connection.close()

    def entries(self, worker_receipt="workerReceiptNonce_123456",
                provider_receipt="providerCleanupNonce_123456"):
        return [
            {
                "purpose": "worker-result",
                "issuer": "worker-attempt-0002",
                "key_id": "worker-key-01",
                "receipt_id": worker_receipt,
            },
            {
                "purpose": "provider-cleanup",
                "issuer": "cloud-provider",
                "key_id": "provider-key-01",
                "receipt_id": provider_receipt,
            },
        ]

    async def consume_on(self, connection, entries):
        return await connection.fetchval(
            "SELECT public.sandbox_broker_consume_receipt_nonces($1::jsonb, $2::timestamptz)",
            json.dumps(entries, sort_keys=True, separators=(",", ":")),
            datetime.now(timezone.utc) + timedelta(minutes=5),
        )

    async def consume(self, entries):
        return await self.consume_on(self.connection, entries)

    async def test_guard_function_is_owned_by_dedicated_receipt_role(self):
        guard = await self.connection.fetchrow(
            """
            SELECT
                pg_catalog.pg_get_userbyid(procedure.proowner) AS owner,
                procedure.prosecdef AS security_definer,
                pg_catalog.has_function_privilege(
                    'sandbox_broker_api', procedure.oid, 'EXECUTE'
                ) AS api_can_execute,
                pg_catalog.has_function_privilege(
                    'sandbox_broker_worker', procedure.oid, 'EXECUTE'
                ) AS worker_can_execute,
                pg_catalog.has_function_privilege(
                    'sandbox_broker_supervisor', procedure.oid, 'EXECUTE'
                ) AS supervisor_can_execute
            FROM pg_catalog.pg_proc AS procedure
            JOIN pg_catalog.pg_namespace AS namespace
              ON namespace.oid = procedure.pronamespace
            WHERE namespace.nspname = 'public'
              AND procedure.proname = 'sandbox_broker_guard_receipt_key_mutation'
              AND procedure.pronargs = 0
            """
        )
        self.assertIsNotNone(guard)
        self.assertEqual(guard["owner"], "sandbox_broker_receipt_owner")
        self.assertIs(guard["security_definer"], False)
        self.assertIs(guard["api_can_execute"], False)
        self.assertIs(guard["worker_can_execute"], False)
        self.assertIs(guard["supervisor_can_execute"], False)

    async def test_migration_creates_active_key_lookup(self):
        key = await self.connection.fetchval(
            "SELECT public.sandbox_broker_lookup_receipt_key($1, $2, $3)",
            "worker-result", "worker-attempt-0002", "worker-key-01",
        )
        self.assertEqual(key, b"w" * 32)

    async def test_trusted_key_material_is_immutable_and_revocation_is_one_way(self):
        with self.assertRaises(asyncpg.ObjectNotInPrerequisiteStateError):
            await self.connection.execute(
                """
                UPDATE public.sandbox_broker_receipt_keys
                SET public_key = $1
                WHERE purpose = 'worker-result'
                  AND issuer = 'worker-attempt-0002'
                  AND key_id = 'worker-key-01'
                """,
                b"x" * 32,
            )

        await self.connection.execute(
            """
            UPDATE public.sandbox_broker_receipt_keys
            SET revoked_at = clock_timestamp()
            WHERE purpose = 'worker-result'
              AND issuer = 'worker-attempt-0002'
              AND key_id = 'worker-key-01'
            """
        )
        with self.assertRaises(asyncpg.ObjectNotInPrerequisiteStateError):
            await self.connection.execute(
                """
                UPDATE public.sandbox_broker_receipt_keys
                SET revoked_at = NULL
                WHERE purpose = 'worker-result'
                  AND issuer = 'worker-attempt-0002'
                  AND key_id = 'worker-key-01'
                """
            )
        with self.assertRaises(asyncpg.ObjectNotInPrerequisiteStateError):
            await self.connection.execute(
                """
                DELETE FROM public.sandbox_broker_receipt_keys
                WHERE purpose = 'worker-result'
                  AND issuer = 'worker-attempt-0002'
                  AND key_id = 'worker-key-01'
                """
            )

        with self.assertRaises(asyncpg.ObjectNotInPrerequisiteStateError):
            await self.connection.execute(
                "TRUNCATE TABLE public.sandbox_broker_receipt_nonces, public.sandbox_broker_receipt_keys"
            )

        # Rotation is represented by a new key identity, never by replacing
        # key bytes under an identity which an in-flight verifier may hold.
        await self.connection.execute(
            """
            INSERT INTO public.sandbox_broker_receipt_keys
                (purpose, issuer, key_id, public_key, not_before, not_after)
            VALUES (
                'worker-result', 'worker-attempt-0002', 'worker-key-02',
                $1, clock_timestamp() - INTERVAL '1 minute',
                clock_timestamp() + INTERVAL '10 minutes'
            )
            """,
            b"n" * 32,
        )
        rotated_key = await self.connection.fetchval(
            """
            SELECT public.sandbox_broker_lookup_receipt_key(
                'worker-result', 'worker-attempt-0002', 'worker-key-02'
            )
            """
        )
        self.assertEqual(rotated_key, b"n" * 32)

    async def test_all_receipt_key_identity_fields_are_immutable(self):
        # The public-key bytes are only one part of the trust identity.
        # Every selector and validity timestamp must remain fixed as well.
        mutations = (
            ("purpose", "'provider-cleanup'"),
            ("issuer", "'substituted-worker-issuer'"),
            ("key_id", "'substituted-key-id'"),
            ("not_before", "clock_timestamp() + INTERVAL '1 hour'"),
            ("not_after", "clock_timestamp() + INTERVAL '2 hours'"),
            ("created_at", "clock_timestamp() + INTERVAL '1 minute'"),
        )
        for column, expression in mutations:
            with self.subTest(column=column):
                with self.assertRaises(asyncpg.ObjectNotInPrerequisiteStateError):
                    await self.connection.execute(
                        f"""
                        UPDATE public.sandbox_broker_receipt_keys
                        SET {column} = {expression}
                        WHERE purpose = 'worker-result'
                          AND issuer = 'worker-attempt-0002'
                          AND key_id = 'worker-key-01'
                        """
                    )

    async def test_revoked_keys_are_not_returned(self):
        await self.connection.execute(
            """
            UPDATE public.sandbox_broker_receipt_keys
            SET revoked_at = clock_timestamp()
            WHERE purpose = 'worker-result'
            """
        )
        key = await self.connection.fetchval(
            "SELECT public.sandbox_broker_lookup_receipt_key($1, $2, $3)",
            "worker-result", "worker-attempt-0002", "worker-key-01",
        )
        self.assertIsNone(key)

    async def test_not_yet_valid_keys_are_not_returned(self):
        await self.connection.execute(
            """
            INSERT INTO public.sandbox_broker_receipt_keys
                (purpose, issuer, key_id, public_key, not_before, not_after)
            VALUES (
                'worker-result', 'worker-attempt-0002', 'worker-key-future',
                $1, clock_timestamp() + INTERVAL '1 hour',
                clock_timestamp() + INTERVAL '2 hours'
            )
            """,
            b"f" * 32,
        )
        key = await self.connection.fetchval(
            "SELECT public.sandbox_broker_lookup_receipt_key($1, $2, $3)",
            "worker-result", "worker-attempt-0002", "worker-key-future",
        )
        self.assertIsNone(key)

    async def test_two_receipts_are_consumed_once(self):
        entries = self.entries()
        self.assertIs(await self.consume(entries), True)
        self.assertIs(await self.consume(entries), False)
        count = await self.connection.fetchval(
            "SELECT count(*) FROM public.sandbox_broker_receipt_nonces"
        )
        self.assertEqual(count, 2)

    async def test_concurrent_replay_attempts_allow_exactly_one_consumer(self):
        other = await asyncpg.connect(DSN)
        try:
            entries = self.entries()
            results = await asyncio.gather(
                self.consume_on(self.connection, entries),
                self.consume_on(other, entries),
            )
        finally:
            await other.close()
        self.assertEqual(sorted(results), [False, True])
        count = await self.connection.fetchval(
            "SELECT count(*) FROM public.sandbox_broker_receipt_nonces"
        )
        self.assertEqual(count, 2)

    async def test_replay_conflict_rolls_back_the_other_new_nonce(self):
        provider = self.entries()[1]
        await self.connection.execute(
            """
            INSERT INTO public.sandbox_broker_receipt_nonces
                (purpose, issuer, key_id, receipt_id, expires_at)
            VALUES ($1, $2, $3, $4, $5)
            """,
            provider["purpose"], provider["issuer"], provider["key_id"],
            provider["receipt_id"], datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        self.assertIs(await self.consume(self.entries()), False)
        worker_count = await self.connection.fetchval(
            """
            SELECT count(*) FROM public.sandbox_broker_receipt_nonces
            WHERE purpose = 'worker-result'
            """
        )
        self.assertEqual(worker_count, 0)

    async def test_concurrent_revocation_waits_for_accepted_receipt_transaction(self):
        other = await asyncpg.connect(DSN)
        revoke_task = None
        try:
            async with self.connection.transaction():
                accepted = await self.consume(self.entries())
                self.assertIs(accepted, True)
                revoke_pid = await other.fetchval("SELECT pg_backend_pid()")
                revoke_task = asyncio.create_task(
                    other.execute(
                        """
                        UPDATE public.sandbox_broker_receipt_keys
                        SET revoked_at = clock_timestamp()
                        WHERE purpose = 'worker-result'
                          AND issuer = 'worker-attempt-0002'
                          AND key_id = 'worker-key-01'
                        """
                    )
                )
                # Wait until PostgreSQL confirms the UPDATE is blocked on a
                # lock; this avoids a timing-only assertion that could pass
                # merely because the second task had not started yet.
                async def wait_until_blocked():
                    for _ in range(100):
                        blocked = await self.connection.fetchval(
                            """
                            SELECT wait_event_type = 'Lock'
                            FROM pg_catalog.pg_stat_activity
                            WHERE pid = $1
                            """,
                            revoke_pid,
                        )
                        if blocked:
                            return
                        await asyncio.sleep(0.05)
                    self.fail("concurrent revocation did not wait on the receipt key lock")

                await wait_until_blocked()
                self.assertFalse(revoke_task.done())
            await asyncio.wait_for(revoke_task, timeout=5)
            revoked = await other.fetchval(
                """
                SELECT revoked_at IS NOT NULL
                FROM public.sandbox_broker_receipt_keys
                WHERE purpose = 'worker-result'
                  AND issuer = 'worker-attempt-0002'
                  AND key_id = 'worker-key-01'
                """
            )
            self.assertIs(revoked, True)
        finally:
            if revoke_task is not None and not revoke_task.done():
                revoke_task.cancel()
                await asyncio.gather(revoke_task, return_exceptions=True)
            await other.close()

    async def test_revoked_provider_key_prevents_partial_consumption(self):
        await self.connection.execute(
            """
            UPDATE public.sandbox_broker_receipt_keys
            SET revoked_at = clock_timestamp()
            WHERE purpose = 'provider-cleanup'
            """
        )
        self.assertIs(await self.consume(self.entries()), False)
        count = await self.connection.fetchval(
            "SELECT count(*) FROM public.sandbox_broker_receipt_nonces"
        )
        self.assertEqual(count, 0)

    async def test_not_yet_valid_provider_key_prevents_partial_consumption(self):
        await self.connection.execute(
            """
            INSERT INTO public.sandbox_broker_receipt_keys
                (purpose, issuer, key_id, public_key, not_before, not_after)
            VALUES (
                'provider-cleanup', 'cloud-provider', 'provider-key-future',
                $1, clock_timestamp() + INTERVAL '1 hour',
                clock_timestamp() + INTERVAL '2 hours'
            )
            """,
            b"f" * 32,
        )
        entries = self.entries()
        entries[1]["key_id"] = "provider-key-future"
        self.assertIs(await self.consume(entries), False)
        count = await self.connection.fetchval(
            "SELECT count(*) FROM public.sandbox_broker_receipt_nonces"
        )
        self.assertEqual(count, 0)

    async def test_replay_expiry_is_bounded_to_fifteen_minutes(self):
        with self.assertRaises(asyncpg.InvalidParameterValueError):
            await self.connection.fetchval(
                "SELECT public.sandbox_broker_consume_receipt_nonces($1::jsonb, $2::timestamptz)",
                json.dumps(self.entries(), sort_keys=True, separators=(",", ":")),
                datetime.now(timezone.utc) + timedelta(minutes=16),
            )
        count = await self.connection.fetchval(
            "SELECT count(*) FROM public.sandbox_broker_receipt_nonces"
        )
        self.assertEqual(count, 0)

    async def test_duplicate_entries_are_rejected(self):
        entries = self.entries()
        entries[1] = dict(entries[0])
        with self.assertRaises(asyncpg.InvalidParameterValueError):
            await self.consume(entries)

    async def test_two_worker_receipts_are_rejected(self):
        entries = self.entries()
        entries[1] = {
            "purpose": "worker-result",
            "issuer": "worker-attempt-0002",
            "key_id": "worker-key-01",
            "receipt_id": "anotherWorkerNonce_123456",
        }
        with self.assertRaises(asyncpg.InvalidParameterValueError):
            await self.consume(entries)
        count = await self.connection.fetchval(
            "SELECT count(*) FROM public.sandbox_broker_receipt_nonces"
        )
        self.assertEqual(count, 0)

    async def test_supervisor_can_call_functions_but_cannot_read_tables(self):
        await self.connection.execute("SET ROLE sandbox_broker_supervisor")
        key = await self.connection.fetchval(
            "SELECT public.sandbox_broker_lookup_receipt_key($1, $2, $3)",
            "worker-result", "worker-attempt-0002", "worker-key-01",
        )
        self.assertEqual(key, b"w" * 32)
        with self.assertRaises(asyncpg.InsufficientPrivilegeError):
            await self.connection.fetch(
                "SELECT * FROM public.sandbox_broker_receipt_keys"
            )
        await self.connection.execute("RESET ROLE")


    async def test_runtime_role_privileges_are_least_privilege(self):
        for role in (
            "sandbox_broker_api",
            "sandbox_broker_worker",
            "sandbox_broker_supervisor",
        ):
            for table in (
                "public.sandbox_broker_receipt_keys",
                "public.sandbox_broker_receipt_nonces",
            ):
                for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
                    allowed = await self.connection.fetchval(
                        "SELECT has_table_privilege($1, $2, $3)",
                        role, table, privilege,
                    )
                    self.assertIs(
                        allowed, False,
                        f"{role} unexpectedly has {privilege} on {table}",
                    )

        for role in ("sandbox_broker_api", "sandbox_broker_worker"):
            for function in (
                "public.sandbox_broker_lookup_receipt_key(text,text,text)",
                "public.sandbox_broker_consume_receipt_nonces(jsonb,timestamp with time zone)",
            ):
                allowed = await self.connection.fetchval(
                    "SELECT has_function_privilege($1, $2, 'EXECUTE')",
                    role, function,
                )
                self.assertIs(allowed, False, f"{role} unexpectedly executes {function}")

        for function in (
            "public.sandbox_broker_lookup_receipt_key(text,text,text)",
            "public.sandbox_broker_consume_receipt_nonces(jsonb,timestamp with time zone)",
        ):
            allowed = await self.connection.fetchval(
                "SELECT has_function_privilege('sandbox_broker_supervisor', $1, 'EXECUTE')",
                function,
            )
            self.assertIs(allowed, True, f"Supervisor cannot execute {function}")


    async def test_concurrent_provider_key_revocation_waits_for_receipt_transaction(self):
        other = await asyncpg.connect(DSN)
        revoke_task = None
        try:
            async with self.connection.transaction():
                self.assertIs(await self.consume(self.entries()), True)
                revoke_pid = await other.fetchval("SELECT pg_backend_pid()")
                revoke_task = asyncio.create_task(
                    other.execute(
                        """
                        UPDATE public.sandbox_broker_receipt_keys
                        SET revoked_at = clock_timestamp()
                        WHERE purpose = 'provider-cleanup'
                          AND issuer = 'cloud-provider'
                          AND key_id = 'provider-key-01'
                        """
                    )
                )
                for _ in range(100):
                    blocked = await self.connection.fetchval(
                        """
                        SELECT wait_event_type = 'Lock'
                        FROM pg_catalog.pg_stat_activity
                        WHERE pid = $1
                        """,
                        revoke_pid,
                    )
                    if blocked:
                        break
                    await asyncio.sleep(0.05)
                else:
                    self.fail("provider-key revocation did not wait on the receipt key lock")
                self.assertFalse(revoke_task.done())
            await asyncio.wait_for(revoke_task, timeout=5)
            revoked = await other.fetchval(
                """
                SELECT revoked_at IS NOT NULL
                FROM public.sandbox_broker_receipt_keys
                WHERE purpose = 'provider-cleanup'
                  AND issuer = 'cloud-provider'
                  AND key_id = 'provider-key-01'
                """
            )
            self.assertIs(revoked, True)
        finally:
            if revoke_task is not None and not revoke_task.done():
                revoke_task.cancel()
                await asyncio.gather(revoke_task, return_exceptions=True)
            await other.close()


if __name__ == "__main__":
    unittest.main()
