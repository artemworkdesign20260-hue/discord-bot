import asyncio
import json
import os
import secrets
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import asyncpg


DSN = os.environ.get("GROX_BROKER_TEST_DSN")
ROOT = Path(__file__).resolve().parents[1]
MIGRATION_E = ROOT / "migrations" / "20261220e_sandbox_broker_base.sql"
MIGRATION_G = ROOT / "migrations" / "20261220g_sandbox_broker_job_api.sql"
MIGRATION_F = ROOT / "migrations" / "20261220f_sandbox_broker_supervisor_cleanup_claim.sql"
MIGRATION_H = ROOT / "migrations" / "20261231h_sandbox_broker_outcome_finalize.sql"
MIGRATION_K = ROOT / "migrations" / "20270101k_sandbox_broker_worker_assignment.sql"
MIGRATION_L = ROOT / "migrations" / "20270101l_sandbox_broker_worker_assignment_history.sql"
MIGRATION_N = ROOT / "migrations" / "20270101n_sandbox_broker_runner_image_allowlist.sql"
MIGRATION_O = ROOT / "migrations" / "20270101o_sandbox_broker_assignment_history_schema_guard.sql"
MIGRATION_P = ROOT / "migrations" / "20270101p_sandbox_broker_outcome_assignment_binding.sql"
MIGRATION_R = ROOT / "migrations" / "20270102r_sandbox_broker_current_assignment_lookup.sql""


@unittest.skipUnless(DSN, "dedicated ephemeral PostgreSQL test service is not configured")
class SandboxBrokerCleanupPostgresTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.database = "grox_cleanup_" + secrets.token_hex(6)
        self.admin = await asyncpg.connect(DSN)
        await self.admin.execute(f'CREATE DATABASE "{self.database}"')
        self.connection = await asyncpg.connect(DSN, database=self.database)

        for role in (
            "sandbox_broker_api",
            "sandbox_broker_worker",
            "sandbox_broker_supervisor",
        ):
            await self.admin.execute(
                f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles "
                f"WHERE rolname = '{role}') THEN CREATE ROLE {role} NOLOGIN; END IF; END $$"
            )

        await self.connection.execute(MIGRATION_E.read_text(encoding="utf-8"))
        await self.connection.execute(MIGRATION_G.read_text(encoding="utf-8"))
        await self.connection.execute(MIGRATION_F.read_text(encoding="utf-8"))
        await self.connection.execute(MIGRATION_H.read_text(encoding="utf-8"))
        await self.connection.execute(MIGRATION_K.read_text(encoding="utf-8"))
        await self.connection.execute(MIGRATION_L.read_text(encoding="utf-8"))
        await self.connection.execute(MIGRATION_N.read_text(encoding="utf-8"))
        await self.connection.execute(MIGRATION_O.read_text(encoding="utf-8"))
        self.image_digest = "c" * 64
        await self.connection.execute(
            """
            INSERT INTO public.sandbox_broker_runner_image_allowlist (
                platform, qa_profile, image_digest
            ) VALUES ('Discord', 'discord-offline-v1', $1)
            ON CONFLICT (platform, qa_profile, image_digest) DO UPDATE
                SET revoked_at = NULL
            """,
            self.image_digest,
        )
        await self.connection.execute(MIGRATION_P.read_text(encoding="utf-8"))
        await self.connection.execute(MIGRATION_R.read_text(encoding="utf-8"))

    async def asyncTearDown(self):
        if getattr(self, "connection", None) is not None:
            await self.connection.close()
        if getattr(self, "admin", None) is not None:
            await self.admin.execute(
                """
                SELECT pg_catalog.pg_terminate_backend(pid)
                FROM pg_catalog.pg_stat_activity
                WHERE datname = $1 AND pid <> pg_backend_pid()
                """,
                self.database,
            )
            await self.admin.execute(f'DROP DATABASE IF EXISTS "{self.database}"')
            await self.admin.close()

    async def create_expired_cleanup_job(self):
        job_id = "cleanup-" + secrets.token_hex(8)
        now = datetime.now(timezone.utc)
        expired = now - timedelta(minutes=1)
        await self.connection.execute(
            """
            INSERT INTO public.sandbox_broker_jobs (
                job_id, idempotency_key, tenant_id, artifact_ref,
                artifact_sha256, platform, qa_profile, state, deadline_at,
                cleanup_lease_owner, cleanup_lease_token_hash,
                cleanup_lease_expires_at, cleanup_lease_deadline_at
            ) VALUES (
                $1, $2, 'tenant-cleanup-test', 'sha256:' || $3, $3,
                'Discord', 'discord-offline-v1', 'CLEANUP_PENDING', $4,
                'supervisor-cleanup-test', $5, $6, $6
            )
            """,
            job_id,
            "idem-" + secrets.token_hex(12),
            "a" * 64,
            now + timedelta(hours=1),
            "b" * 64,
            expired,
        )
        return job_id

    async def claim_cleanup(self, connection=None):
        connection = connection or self.connection
        return await connection.fetchval(
            """
            SELECT public.sandbox_broker_claim_cleanup(
                'supervisor-claim-test', $1, 60
            )
            """,
            "c" * 64,
        )

    async def assign_worker(self, job_id, artifact_sha256):
        worker_id = "worker-" + secrets.token_hex(8)
        return await self.connection.fetchval(
            """
            SELECT public.sandbox_broker_assign_worker(
                $1, 'supervisor-outcome-test', $2, 1, 1,
                'tenant-outcome-test', $3, $4, $5
            )
            """,
            job_id, "e" * 64, artifact_sha256, worker_id, self.image_digest,
        )

    async def create_running_execution_job(self, *, assign=True):
        job_id = "running-" + secrets.token_hex(8)
        artifact_sha256 = "d" * 64
        execution_token = "e" * 64
        now = datetime.now(timezone.utc)
        await self.connection.execute(
            """
            INSERT INTO public.sandbox_broker_jobs (
                job_id, idempotency_key, tenant_id, artifact_ref,
                artifact_sha256, platform, qa_profile, state,
                attempt_count, deadline_at, lease_owner, lease_token_hash,
                lease_expires_at, lease_deadline_at, revision, started_at
            ) VALUES (
                $1, $2, 'tenant-outcome-test', 'sha256:' || $3,
                $3, 'Discord', 'discord-offline-v1', 'RUNNING',
                1, $4, 'supervisor-outcome-test', $5,
                $6, $7, 1, $8
            )
            """,
            job_id,
            "idem-" + secrets.token_hex(12),
            artifact_sha256,
            now + timedelta(hours=1),
            execution_token,
            now + timedelta(minutes=5),
            now + timedelta(minutes=10),
            now,
        )
        if assign:
            self.assertTrue(await self.assign_worker(job_id, artifact_sha256))
        return job_id, artifact_sha256, execution_token

    async def record_outcome(self, connection, job_id, artifact_sha256, token, *, revision=1):
        return await connection.fetchval(
            """
            SELECT public.sandbox_broker_record_outcome(
                $1, 'supervisor-outcome-test', $2, $4, $3,
                'FAILED', FALSE, FALSE, FALSE
            )
            """,
            job_id,
            token,
            artifact_sha256,
            revision,
        )


    async def test_current_assignment_lookup_returns_full_ledger_snapshot(self):
        job_id, artifact_sha256, _ = await self.create_running_execution_job()
        row = await self.connection.fetchrow(
            """
            SELECT worker_id, lease_revision, assigned_at, lease_deadline_at
            FROM public.sandbox_broker_worker_assignments
            WHERE job_id = $1 AND attempt_count = 1
            """,
            job_id,
        )
        snapshot = await self.connection.fetchval(
            """
            SELECT public.sandbox_broker_lookup_current_worker_assignment($1, 1, $2, $3)
            """,
            job_id, row["worker_id"], row["lease_revision"],
        )
        self.assertEqual(snapshot, {
            "job_id": job_id,
            "tenant_id": "tenant-outcome-test",
            "attempt_count": 1,
            "worker_id": row["worker_id"],
            "lease_revision": row["lease_revision"],
            "artifact_sha256": artifact_sha256,
            "platform": "Discord",
            "qa_profile": "discord-offline-v1",
            "runner_image_digest": self.image_digest,
            "assigned_at": row["assigned_at"].isoformat(),
            "lease_deadline_at": row["lease_deadline_at"].isoformat(),
        } if isinstance(snapshot.get("assigned_at"), str) else {
            "job_id": job_id,
            "tenant_id": "tenant-outcome-test",
            "attempt_count": 1,
            "worker_id": row["worker_id"],
            "lease_revision": row["lease_revision"],
            "artifact_sha256": artifact_sha256,
            "platform": "Discord",
            "qa_profile": "discord-offline-v1",
            "runner_image_digest": self.image_digest,
            "assigned_at": row["assigned_at"],
            "lease_deadline_at": row["lease_deadline_at"],
        })

    async def test_current_assignment_lookup_rejects_stale_or_mismatched_identity(self):
        job_id, _, _ = await self.create_running_execution_job()
        row = await self.connection.fetchrow(
            """
            SELECT worker_id, lease_revision
            FROM public.sandbox_broker_worker_assignments
            WHERE job_id = $1 AND attempt_count = 1
            """,
            job_id,
        )
        self.assertIsNone(await self.connection.fetchval(
            "SELECT public.sandbox_broker_lookup_current_worker_assignment($1, 1, $2, $3)",
            job_id, "worker-stale-0001", row["lease_revision"],
        ))
        self.assertIsNone(await self.connection.fetchval(
            "SELECT public.sandbox_broker_lookup_current_worker_assignment($1, 2, $2, $3)",
            job_id, row["worker_id"], row["lease_revision"],
        ))

    async def test_current_assignment_lookup_is_supervisor_only(self):
        function = "public.sandbox_broker_lookup_current_worker_assignment(text,integer,text,bigint)"
        privileges = await self.connection.fetchrow(
            """
            SELECT
                has_function_privilege('sandbox_broker_supervisor', $1, 'EXECUTE'),
                has_function_privilege('sandbox_broker_api', $1, 'EXECUTE'),
                has_function_privilege('sandbox_broker_worker', $1, 'EXECUTE'),
                has_function_privilege('sandbox_broker_cleanup_owner', $1, 'EXECUTE')
            """,
            function,
        )
        self.assertEqual(tuple(privileges.values()), (True, False, False, True))


    async def test_outcome_function_and_assignment_ledger_use_narrow_privileges(self):
        privileges = await self.connection.fetchrow(
            """
            SELECT
                has_table_privilege(
                    'sandbox_broker_cleanup_owner',
                    'public.sandbox_broker_worker_assignments', 'SELECT'
                ) AS cleanup_owner_can_select,
                has_table_privilege(
                    'sandbox_broker_cleanup_owner',
                    'public.sandbox_broker_worker_assignments', 'INSERT'
                ) AS cleanup_owner_can_insert,
                has_table_privilege(
                    'sandbox_broker_cleanup_owner',
                    'public.sandbox_broker_worker_assignments', 'UPDATE'
                ) AS cleanup_owner_can_update,
                has_table_privilege(
                    'sandbox_broker_cleanup_owner',
                    'public.sandbox_broker_worker_assignments', 'DELETE'
                ) AS cleanup_owner_can_delete,
                has_table_privilege(
                    'sandbox_broker_supervisor',
                    'public.sandbox_broker_worker_assignments', 'SELECT'
                ) AS supervisor_can_select,
                has_function_privilege(
                    'sandbox_broker_supervisor',
                    'public.sandbox_broker_record_outcome(text,text,text,bigint,text,text,boolean,boolean,boolean)',
                    'EXECUTE'
                ) AS supervisor_can_record,
                has_function_privilege(
                    'sandbox_broker_api',
                    'public.sandbox_broker_record_outcome(text,text,text,bigint,text,text,boolean,boolean,boolean)',
                    'EXECUTE'
                ) AS api_can_record,
                has_function_privilege(
                    'sandbox_broker_worker',
                    'public.sandbox_broker_record_outcome(text,text,text,bigint,text,text,boolean,boolean,boolean)',
                    'EXECUTE'
                ) AS worker_can_record,
                EXISTS (
                    SELECT 1
                    FROM pg_catalog.pg_proc procedure
                    CROSS JOIN LATERAL pg_catalog.aclexplode(
                        COALESCE(
                            procedure.proacl,
                            pg_catalog.acldefault('f', procedure.proowner)
                        )
                    ) privilege
                    WHERE procedure.oid = to_regprocedure(
                        'public.sandbox_broker_record_outcome(text,text,text,bigint,text,text,boolean,boolean,boolean)'
                    )
                      AND (
                          privilege.grantee = 0
                          OR privilege.grantee NOT IN (
                              procedure.proowner,
                              (SELECT oid FROM pg_catalog.pg_roles
                               WHERE rolname = 'sandbox_broker_supervisor')
                          )
                          OR privilege.is_grantable
                      )
                ) AS unexpected_function_grants
            """
        )
        self.assertEqual(
            tuple(privileges.values()),
            (True, False, False, False, False, True, False, False, False),
        )

    async def test_passed_outcome_requires_authenticated_worker_receipt(self):
        job_id, artifact_sha256, token = await self.create_running_execution_job()
        with self.assertRaisesRegex(
            asyncpg.PostgresError,
            "PASSED outcome requires authenticated Worker receipt integration",
        ):
            await self.connection.fetchval(
                """
                SELECT public.sandbox_broker_record_outcome(
                    $1, 'supervisor-outcome-test', $2, 1, $3,
                    'PASSED', TRUE, TRUE, TRUE
                )
                """,
                job_id, token, artifact_sha256,
            )
        row = await self.connection.fetchrow(
            """
            SELECT state, revision, outcome_candidate, lease_owner,
                   lease_token_hash, assigned_worker_id
            FROM public.sandbox_broker_jobs WHERE job_id = $1
            """,
            job_id,
        )
        self.assertEqual(row["state"], "RUNNING")
        self.assertEqual(row["revision"], 1)
        self.assertIsNone(row["outcome_candidate"])
        self.assertEqual(row["lease_owner"], "supervisor-outcome-test")
        self.assertEqual(row["lease_token_hash"].strip(), token)
        self.assertIsNotNone(row["assigned_worker_id"])

    async def test_missing_worker_assignment_cannot_record_outcome(self):
        job_id, artifact_sha256, token = await self.create_running_execution_job(assign=False)
        accepted = await self.record_outcome(
            self.connection, job_id, artifact_sha256, token
        )
        self.assertFalse(accepted)
        row = await self.connection.fetchrow(
            """
            SELECT state, revision, outcome_candidate, lease_owner,
                   lease_token_hash, assigned_worker_id
            FROM public.sandbox_broker_jobs WHERE job_id = $1
            """,
            job_id,
        )
        self.assertEqual(row["state"], "RUNNING")
        self.assertEqual(row["revision"], 1)
        self.assertIsNone(row["outcome_candidate"])
        self.assertEqual(row["lease_owner"], "supervisor-outcome-test")
        self.assertEqual(row["lease_token_hash"].strip(), token)
        self.assertIsNone(row["assigned_worker_id"])

    async def test_outcome_rejects_each_mutated_current_assignment_identity_field(self):
        job_id, artifact_sha256, token = await self.create_running_execution_job()
        original = await self.connection.fetchrow(
            """
            SELECT tenant_id, artifact_sha256, assigned_worker_id,
                   runner_image_digest, lease_deadline_at, worker_assigned_at
            FROM public.sandbox_broker_jobs WHERE job_id = $1
            """,
            job_id,
        )
        alternate_image_digest = "f" * 64
        await self.connection.execute(
            """
            INSERT INTO public.sandbox_broker_runner_image_allowlist (
                platform, qa_profile, image_digest
            ) VALUES ('Discord', 'discord-offline-v1', $1)
            """,
            alternate_image_digest,
        )
        changed_values = {
            "tenant_id": "tenant-other-99",
            "artifact_sha256": "f" * 64,
            "assigned_worker_id": "worker-other-0003",
            "runner_image_digest": alternate_image_digest,
            "lease_deadline_at": original["lease_deadline_at"] - timedelta(seconds=1),
            "worker_assigned_at": original["worker_assigned_at"] + timedelta(seconds=1),
        }
        for column, changed_value in changed_values.items():
            with self.subTest(column=column):
                if column == "artifact_sha256":
                    await self.connection.execute(
                        """
                        UPDATE public.sandbox_broker_jobs
                        SET artifact_sha256 = $2::char(64), artifact_ref = 'sha256:' || $2::text
                        WHERE job_id = $1
                        """,
                        job_id,
                        changed_value,
                    )
                else:
                    await self.connection.execute(
                        f"UPDATE public.sandbox_broker_jobs SET {column} = $2 WHERE job_id = $1",
                        job_id,
                        changed_value,
                    )
                accepted = await self.record_outcome(
                    self.connection, job_id, artifact_sha256, token
                )
                self.assertFalse(accepted)
                row = await self.connection.fetchrow(
                    "SELECT state, outcome_candidate FROM public.sandbox_broker_jobs WHERE job_id = $1",
                    job_id,
                )
                self.assertEqual(row["state"], "RUNNING")
                self.assertIsNone(row["outcome_candidate"])
                if column == "artifact_sha256":
                    await self.connection.execute(
                        """
                        UPDATE public.sandbox_broker_jobs
                        SET artifact_sha256 = $2::char(64), artifact_ref = 'sha256:' || $2::text
                        WHERE job_id = $1
                        """,
                        job_id,
                        original[column],
                    )
                else:
                    await self.connection.execute(
                        f"UPDATE public.sandbox_broker_jobs SET {column} = $2 WHERE job_id = $1",
                        job_id,
                        original[column],
                    )

    async def test_previous_attempt_assignment_cannot_record_current_outcome(self):
        job_id, artifact_sha256, token = await self.create_running_execution_job()
        await self.connection.execute(
            """
            UPDATE public.sandbox_broker_jobs
            SET attempt_count = 2, revision = 2
            WHERE job_id = $1
            """,
            job_id,
        )
        accepted = await self.record_outcome(
            self.connection, job_id, artifact_sha256, token, revision=2
        )
        self.assertFalse(accepted)
        row = await self.connection.fetchrow(
            """
            SELECT state, revision, outcome_candidate, assigned_worker_id,
                   assigned_attempt_count
            FROM public.sandbox_broker_jobs WHERE job_id = $1
            """,
            job_id,
        )
        self.assertEqual(row["state"], "RUNNING")
        self.assertEqual(row["revision"], 2)
        self.assertIsNone(row["outcome_candidate"])
        self.assertIsNotNone(row["assigned_worker_id"])
        self.assertEqual(row["assigned_attempt_count"], 1)

    async def create_claimed_outcome_job(self):
        job_id = "outcome-" + secrets.token_hex(8)
        artifact_sha256 = "d" * 64
        execution_token = "e" * 64
        now = datetime.now(timezone.utc)
        await self.connection.execute(
            """
            INSERT INTO public.sandbox_broker_jobs (
                job_id, idempotency_key, tenant_id, artifact_ref,
                artifact_sha256, platform, qa_profile, state,
                attempt_count, deadline_at, lease_owner, lease_token_hash,
                lease_expires_at, lease_deadline_at, revision, started_at
            ) VALUES (
                $1, $2, 'tenant-outcome-test', 'sha256:' || $3,
                $3, 'Discord', 'discord-offline-v1', 'RUNNING',
                1, $4, 'supervisor-outcome-test', $5,
                $6, $7, 1, $8
            )
            """,
            job_id,
            "idem-" + secrets.token_hex(12),
            artifact_sha256,
            now + timedelta(hours=1),
            execution_token,
            now + timedelta(minutes=5),
            now + timedelta(minutes=10),
            now,
        )
        self.assertTrue(await self.assign_worker(job_id, artifact_sha256))
        recorded = await self.connection.fetchval(
            """
            SELECT public.sandbox_broker_record_outcome(
                $1, 'supervisor-outcome-test', $2, 1, $3,
                'FAILED', FALSE, FALSE, FALSE
            )
            """,
            job_id,
            execution_token,
            artifact_sha256,
        )
        self.assertTrue(recorded)
        cleanup_token = "f" * 64
        claimed_raw = await self.connection.fetchval(
            "SELECT public.sandbox_broker_claim_cleanup('supervisor-cleanup-test', $1, 60)",
            cleanup_token,
        )
        self.assertIsNotNone(claimed_raw)
        claimed = json.loads(claimed_raw) if isinstance(claimed_raw, str) else claimed_raw
        self.assertEqual(claimed["job_id"], job_id)
        return job_id, claimed["cleanup_revision"], cleanup_token

    async def wait_until_connection_is_lock_blocked(self, connection):
        for _ in range(100):
            waiting = await self.admin.fetchval(
                """
                SELECT wait_event_type = 'Lock'
                FROM pg_catalog.pg_stat_activity
                WHERE pid = $1
                """,
                connection.get_server_pid(),
            )
            if waiting:
                return
            await asyncio.sleep(0.02)
        self.fail("concurrent PostgreSQL operation did not block on the expected row lock")

    async def finish_cleanup(self, connection, job_id, revision, token):
        return await connection.fetchval(
            """
            SELECT public.sandbox_broker_finish_cleanup(
                $1, 'supervisor-cleanup-test', $2, $3, FALSE, 'CLEANUP_UNCONFIRMED'
            )
            """,
            job_id,
            token,
            revision,
        )

    async def heartbeat_cleanup(self, connection, job_id, revision, token):
        return await connection.fetchval(
            """
            SELECT public.sandbox_broker_heartbeat_cleanup(
                $1, 'supervisor-cleanup-test', $2, $3, 60
            )
            """,
            job_id,
            token,
            revision,
        )

    async def test_concurrent_new_attempt_fences_stale_outcome_after_row_lock(self):
        job_id, artifact_sha256, token = await self.create_running_execution_job()
        other = await asyncpg.connect(DSN, database=self.database)
        try:
            async with self.connection.transaction():
                await self.connection.execute(
                    """
                    UPDATE public.sandbox_broker_jobs
                    SET attempt_count = 2, revision = 2
                    WHERE job_id = $1
                    """,
                    job_id,
                )
                stale_outcome = asyncio.create_task(
                    self.record_outcome(other, job_id, artifact_sha256, token)
                )
                await self.wait_until_connection_is_lock_blocked(other)

            self.assertFalse(await asyncio.wait_for(stale_outcome, timeout=5))
            row = await self.connection.fetchrow(
                """
                SELECT state, revision, attempt_count, assigned_attempt_count,
                       outcome_candidate
                FROM public.sandbox_broker_jobs WHERE job_id = $1
                """,
                job_id,
            )
            self.assertEqual(row["state"], "RUNNING")
            self.assertEqual(row["revision"], 2)
            self.assertEqual(row["attempt_count"], 2)
            self.assertEqual(row["assigned_attempt_count"], 1)
            self.assertIsNone(row["outcome_candidate"])
        finally:
            await other.close()

    async def test_expired_execution_lease_cannot_record_outcome(self):
        job_id, artifact_sha256, token = await self.create_running_execution_job()
        await self.connection.execute(
            """
            UPDATE public.sandbox_broker_jobs
            SET lease_expires_at = clock_timestamp() - interval '1 second'
            WHERE job_id = $1
            """,
            job_id,
        )
        accepted = await self.record_outcome(
            self.connection, job_id, artifact_sha256, token
        )
        self.assertFalse(accepted)
        state, revision = await self.connection.fetchrow(
            "SELECT state, revision FROM public.sandbox_broker_jobs WHERE job_id = $1",
            job_id,
        )
        self.assertEqual(state, "RUNNING")
        self.assertEqual(revision, 1)

    async def test_expired_execution_lease_quarantine_wins_over_concurrent_outcome(self):
        job_id, artifact_sha256, token = await self.create_running_execution_job()
        async with self.connection.transaction():
            # Expire the lease inside the same uncommitted transaction that
            # runs the sweeper. The competing outcome sees the previously
            # committed live tuple, waits on this row lock, then rechecks the
            # quarantined tuple after commit.
            await self.connection.execute(
                """
                UPDATE public.sandbox_broker_jobs
                SET lease_expires_at = clock_timestamp() - interval '1 second'
                WHERE job_id = $1
                """,
                job_id,
            )
            await self.connection.fetchval(
                "SELECT public.sandbox_broker_claim_job('supervisor-sweeper-test', $1, 60)",
                "9" * 64,
            )
            competing = await asyncpg.connect(DSN, database=self.database)
            outcome_task = asyncio.create_task(
                self.record_outcome(competing, job_id, artifact_sha256, token)
            )
            try:
                await self.wait_until_connection_is_lock_blocked(competing)
            finally:
                # The first transaction commits on context exit; the blocked
                # outcome must then re-evaluate the RUNNING/live-lease predicate.
                pass

        accepted = await outcome_task
        await competing.close()
        self.assertFalse(accepted)
        state, revision, owner, lease_hash, candidate = await self.connection.fetchrow(
            """
            SELECT state, revision, lease_owner, lease_token_hash, outcome_candidate
            FROM public.sandbox_broker_jobs WHERE job_id = $1
            """,
            job_id,
        )
        self.assertEqual(state, "NEEDS_RECONCILIATION")
        self.assertEqual(revision, 2)
        self.assertIsNone(owner)
        self.assertIsNone(lease_hash)
        self.assertIsNone(candidate)

    async def test_concurrent_cleanup_claim_assigns_one_lease_per_job(self):
        job_id, artifact_sha256, execution_token = (
            await self.create_running_execution_job()
        )
        self.assertTrue(
            await self.record_outcome(
                self.connection, job_id, artifact_sha256, execution_token
            )
        )
        other = await asyncpg.connect(DSN, database=self.database)
        try:
            async with self.connection.transaction():
                first_raw = await self.claim_cleanup(self.connection)
                self.assertIsNotNone(first_raw)
                first = (
                    json.loads(first_raw)
                    if isinstance(first_raw, str)
                    else first_raw
                )
                self.assertEqual(first["job_id"], job_id)

                # The first claim holds the selected row lock until commit.
                # A concurrent claimant must skip it rather than issue a
                # second cleanup lease for the same resource.
                second = await self.claim_cleanup(other)
                self.assertIsNone(second)

            row = await self.connection.fetchrow(
                """
                SELECT state, cleanup_attempt_count, cleanup_lease_owner,
                       cleanup_revision
                FROM public.sandbox_broker_jobs
                WHERE job_id = $1
                """,
                job_id,
            )
            self.assertEqual(row["state"], "CLEANUP_PENDING")
            self.assertEqual(row["cleanup_attempt_count"], 1)
            self.assertEqual(row["cleanup_lease_owner"], "supervisor-claim-test")
            self.assertEqual(row["cleanup_revision"], 1)
        finally:
            await other.close()

    async def test_duplicate_concurrent_execution_outcome_only_transitions_once(self):
        job_id, artifact_sha256, token = await self.create_running_execution_job()
        other = await asyncpg.connect(DSN, database=self.database)
        try:
            async with self.connection.transaction():
                first = await self.record_outcome(
                    self.connection, job_id, artifact_sha256, token
                )
                self.assertTrue(first)
                duplicate = asyncio.create_task(
                    self.record_outcome(other, job_id, artifact_sha256, token)
                )
                await self.wait_until_connection_is_lock_blocked(other)
            self.assertFalse(await asyncio.wait_for(duplicate, timeout=5))
            state, revision = await self.connection.fetchrow(
                "SELECT state, revision FROM public.sandbox_broker_jobs WHERE job_id = $1",
                job_id,
            )
            self.assertEqual(state, "CLEANUP_PENDING")
            self.assertEqual(revision, 2)
        finally:
            await other.close()

    async def test_cleanup_finalization_serializes_before_concurrent_heartbeat(self):
        job_id, revision, token = await self.create_claimed_outcome_job()
        other = await asyncpg.connect(DSN, database=self.database)
        try:
            async with self.connection.transaction():
                finalized = await self.finish_cleanup(
                    self.connection, job_id, revision, token
                )
                self.assertTrue(finalized)
                heartbeat = asyncio.create_task(
                    self.heartbeat_cleanup(other, job_id, revision, token)
                )
                await self.wait_until_connection_is_lock_blocked(other)
            self.assertFalse(await asyncio.wait_for(heartbeat, timeout=5))
        finally:
            await other.close()

    async def test_cleanup_finalization_rechecks_lease_expiry_after_row_lock_wait(self):
        job_id, revision, token = await self.create_claimed_outcome_job()
        other = await asyncpg.connect(DSN, database=self.database)
        try:
            async with self.connection.transaction():
                await self.connection.execute(
                    """
                    UPDATE public.sandbox_broker_jobs
                    SET cleanup_lease_expires_at = clock_timestamp() - interval '1 second'
                    WHERE job_id = $1
                    """,
                    job_id,
                )
                finalize = asyncio.create_task(
                    self.finish_cleanup(other, job_id, revision, token)
                )
                await self.wait_until_connection_is_lock_blocked(other)
            self.assertFalse(await asyncio.wait_for(finalize, timeout=5))
            state, manual_review = await self.connection.fetchrow(
                """
                SELECT state, cleanup_manual_review_required
                FROM public.sandbox_broker_jobs WHERE job_id = $1
                """,
                job_id,
            )
            self.assertEqual(state, "CLEANUP_PENDING")
            self.assertFalse(manual_review)
        finally:
            await other.close()

    async def test_duplicate_concurrent_cleanup_finalization_only_commits_once(self):
        job_id, revision, token = await self.create_claimed_outcome_job()
        other = await asyncpg.connect(DSN, database=self.database)
        try:
            async with self.connection.transaction():
                first = await self.finish_cleanup(
                    self.connection, job_id, revision, token
                )
                self.assertTrue(first)
                duplicate = asyncio.create_task(
                    self.finish_cleanup(other, job_id, revision, token)
                )
                await self.wait_until_connection_is_lock_blocked(other)
            self.assertFalse(await asyncio.wait_for(duplicate, timeout=5))
            state = await self.connection.fetchval(
                "SELECT state FROM public.sandbox_broker_jobs WHERE job_id = $1",
                job_id,
            )
            self.assertEqual(state, "NEEDS_RECONCILIATION")
        finally:
            await other.close()

    async def test_cleanup_claim_skips_heartbeat_locked_live_lease(self):
        job_id = await self.create_expired_cleanup_job()
        await self.connection.execute(
            """
            UPDATE public.sandbox_broker_jobs
            SET cleanup_lease_expires_at = clock_timestamp() + interval '2 minutes',
                cleanup_lease_deadline_at = clock_timestamp() + interval '5 minutes',
                cleanup_revision = 1
            WHERE job_id = $1
            """,
            job_id,
        )
        other = await asyncpg.connect(DSN, database=self.database)
        try:
            async with self.connection.transaction():
                heartbeat = await self.heartbeat_cleanup(
                    self.connection, job_id, 1, "b" * 64
                )
                self.assertTrue(heartbeat)
                # The quarantine selector uses SKIP LOCKED: it must not wait
                # behind the active heartbeat transaction or quarantine its
                # still-live lease from a stale statement snapshot.
                self.assertIsNone(await self.claim_cleanup(other))
                state = await other.fetchval(
                    "SELECT state FROM public.sandbox_broker_jobs WHERE job_id = $1",
                    job_id,
                )
                self.assertEqual(state, "CLEANUP_PENDING")

            state, expires_at = await self.connection.fetchrow(
                """
                SELECT state, cleanup_lease_expires_at
                FROM public.sandbox_broker_jobs WHERE job_id = $1
                """,
                job_id,
            )
            self.assertEqual(state, "CLEANUP_PENDING")
            self.assertGreater(expires_at, datetime.now(timezone.utc))
        finally:
            await other.close()

    async def test_expired_cleanup_quarantine_processes_at_most_one_hundred_rows(self):
        job_ids = [await self.create_expired_cleanup_job() for _ in range(101)]

        self.assertIsNone(await self.claim_cleanup())
        counts = await self.connection.fetchrow(
            """
            SELECT
                count(*) FILTER (WHERE state = 'NEEDS_RECONCILIATION') AS quarantined,
                count(*) FILTER (WHERE state = 'CLEANUP_PENDING') AS pending
            FROM public.sandbox_broker_jobs
            WHERE job_id = ANY($1::text[])
            """,
            job_ids,
        )
        self.assertEqual(counts["quarantined"], 100)
        self.assertEqual(counts["pending"], 1)

        self.assertIsNone(await self.claim_cleanup())
        remaining = await self.connection.fetchval(
            """
            SELECT count(*) FROM public.sandbox_broker_jobs
            WHERE job_id = ANY($1::text[]) AND state = 'NEEDS_RECONCILIATION'
            """,
            job_ids,
        )
        self.assertEqual(remaining, 101)

    async def test_quarantine_skips_rows_locked_by_another_transaction(self):
        job_id = await self.create_expired_cleanup_job()
        other = await asyncpg.connect(DSN, database=self.database)
        try:
            async with self.connection.transaction():
                await self.connection.fetchrow(
                    "SELECT job_id FROM public.sandbox_broker_jobs WHERE job_id = $1 FOR UPDATE",
                    job_id,
                )
                result = await self.claim_cleanup(other)
                self.assertIsNone(result)
                state = await other.fetchval(
                    "SELECT state FROM public.sandbox_broker_jobs WHERE job_id = $1",
                    job_id,
                )
                self.assertEqual(state, "CLEANUP_PENDING")

            self.assertIsNone(await self.claim_cleanup(other))
            state = await other.fetchval(
                "SELECT state FROM public.sandbox_broker_jobs WHERE job_id = $1",
                job_id,
            )
            self.assertEqual(state, "NEEDS_RECONCILIATION")
        finally:
            await other.close()


if __name__ == "__main__":
    unittest.main()
