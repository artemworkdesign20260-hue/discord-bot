import asyncio
import os
import secrets
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import asyncpg


DSN = os.environ.get("GROX_BROKER_TEST_DSN")
ROOT = Path(__file__).resolve().parents[1]
MIGRATION_K = ROOT / "migrations" / "20270101k_sandbox_broker_worker_assignment.sql"
MIGRATION_L = ROOT / "migrations" / "20270101l_sandbox_broker_worker_assignment_history.sql"
MIGRATION_N = ROOT / "migrations" / "20270101n_sandbox_broker_runner_image_allowlist.sql"
MIGRATION_O = ROOT / "migrations" / "20270101o_sandbox_broker_assignment_history_schema_guard.sql"


@unittest.skipUnless(DSN, "dedicated ephemeral PostgreSQL test service is not configured")
class SandboxBrokerWorkerAssignmentPostgresTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.connection = await asyncpg.connect(DSN)
        for role in ("sandbox_broker_api", "sandbox_broker_worker", "sandbox_broker_supervisor"):
            await self.connection.execute(
                f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') "
                f"THEN CREATE ROLE {role} NOLOGIN; END IF; END $$"
            )
        await self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS public.sandbox_broker_jobs (
                job_id TEXT PRIMARY KEY
            )
            """
        )
        await self.connection.execute(
            """
            ALTER TABLE public.sandbox_broker_jobs
                ADD COLUMN IF NOT EXISTS state TEXT,
                ADD COLUMN IF NOT EXISTS lease_owner TEXT,
                ADD COLUMN IF NOT EXISTS lease_token_hash CHAR(64),
                ADD COLUMN IF NOT EXISTS revision BIGINT,
                ADD COLUMN IF NOT EXISTS attempt_count INTEGER,
                ADD COLUMN IF NOT EXISTS tenant_id TEXT,
                ADD COLUMN IF NOT EXISTS artifact_sha256 CHAR(64),
                ADD COLUMN IF NOT EXISTS platform TEXT,
                ADD COLUMN IF NOT EXISTS qa_profile TEXT,
                ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS lease_deadline_at TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS outcome_candidate JSONB
            """
        )
        await self.connection.execute(MIGRATION_K.read_text(encoding="utf-8"))
        await self.connection.execute(MIGRATION_L.read_text(encoding="utf-8"))
        await self.connection.execute(MIGRATION_N.read_text(encoding="utf-8"))
        await self.connection.execute(MIGRATION_O.read_text(encoding="utf-8"))
        self.supervisor_id = "supervisor-test-01"
        self.token_hash = "a" * 64
        self.tenant_id = "tenant-test-001"
        self.artifact_sha256 = "b" * 64
        self.image_digest = "c" * 64
        self.now = datetime.now(timezone.utc)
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

    async def asyncTearDown(self):
        await self.connection.close()

    async def create_job(self, *, lease_expires_at=None):
        job_id = "job-test-" + secrets.token_hex(8)
        expires = lease_expires_at or self.now + timedelta(minutes=2)
        await self.connection.execute(
            """
            INSERT INTO public.sandbox_broker_jobs (
                job_id, state, lease_owner, lease_token_hash, revision,
                attempt_count, tenant_id, artifact_sha256, platform, qa_profile,
                lease_expires_at, lease_deadline_at, updated_at
            ) VALUES ($1, 'RUNNING', $2, $3, 7, 1, $4, $5, 'Discord',
                      'discord-offline-v1', $6, $7, $8)
            """,
            job_id, self.supervisor_id, self.token_hash, self.tenant_id,
            self.artifact_sha256, expires, self.now + timedelta(minutes=3), self.now,
        )
        return job_id

    async def assign(self, job_id, worker_id, *, revision=7, attempt=1,
                     tenant_id=None, artifact_sha256=None, image_digest=None):
        return await self.connection.fetchval(
            """
            SELECT public.sandbox_broker_assign_worker(
                $1, $2, $3, $4, $5, $6, $7, $8, $9
            )
            """,
            job_id, self.supervisor_id, self.token_hash, revision, attempt,
            tenant_id or self.tenant_id, artifact_sha256 or self.artifact_sha256,
            worker_id, image_digest or self.image_digest,
        )

    async def test_assignment_and_immutable_history_commit_atomically(self):
        job_id = await self.create_job()
        worker_id = "worker-" + secrets.token_hex(8)
        await self.connection.execute("SET ROLE sandbox_broker_supervisor")
        try:
            self.assertIs(await self.assign(job_id, worker_id), True)
            self.assertIs(await self.assign(job_id, worker_id), False)
            with self.assertRaises(asyncpg.InsufficientPrivilegeError):
                await self.connection.fetch(
                    "SELECT * FROM public.sandbox_broker_worker_assignments"
                )
            with self.assertRaises(asyncpg.InsufficientPrivilegeError):
                await self.connection.fetch(
                    "SELECT * FROM public.sandbox_broker_jobs"
                )
            with self.assertRaises(asyncpg.InsufficientPrivilegeError):
                await self.connection.fetch(
                    "SELECT * FROM public.sandbox_broker_runner_image_allowlist"
                )
        finally:
            await self.connection.execute("RESET ROLE")

        job = await self.connection.fetchrow(
            """
            SELECT assigned_worker_id, assigned_attempt_count, runner_image_digest,
                   worker_assigned_at
            FROM public.sandbox_broker_jobs WHERE job_id = $1
            """,
            job_id,
        )
        history = await self.connection.fetchrow(
            """
            SELECT worker_id, attempt_count, lease_revision, artifact_sha256,
                   runner_image_digest
            FROM public.sandbox_broker_worker_assignments
            WHERE job_id = $1
            """,
            job_id,
        )
        self.assertEqual(job["assigned_worker_id"], worker_id)
        self.assertEqual(job["assigned_attempt_count"], 1)
        self.assertEqual(job["runner_image_digest"].strip(), self.image_digest)
        self.assertIsNotNone(job["worker_assigned_at"])
        self.assertEqual(history["worker_id"], worker_id)
        self.assertEqual(history["attempt_count"], 1)
        self.assertEqual(history["lease_revision"], 7)
        self.assertEqual(history["artifact_sha256"].strip(), self.artifact_sha256)
        self.assertEqual(history["runner_image_digest"].strip(), self.image_digest)
        with self.assertRaises(asyncpg.CheckViolationError):
            await self.connection.execute(
                """
                UPDATE public.sandbox_broker_jobs
                SET runner_image_digest = $2
                WHERE job_id = $1
                """,
                job_id, "d" * 64,
            )

        with self.assertRaises(asyncpg.CheckViolationError):
            await self.connection.execute(
                """
                UPDATE public.sandbox_broker_jobs
                SET assigned_worker_id = NULL,
                    assigned_attempt_count = NULL,
                    runner_image_digest = NULL,
                    worker_assigned_at = NULL
                WHERE job_id = $1
                """,
                job_id,
            )

        with self.assertRaises(asyncpg.CheckViolationError):
            await self.connection.execute(
                """
                UPDATE public.sandbox_broker_jobs
                SET assigned_attempt_count = 2
                WHERE job_id = $1
                """,
                job_id,
            )

    async def test_stale_lease_or_assignment_binding_is_rejected(self):
        job_id = await self.create_job()
        self.assertIs(await self.assign(job_id, "worker-" + secrets.token_hex(8), revision=8), False)
        self.assertIs(
            await self.assign(
                job_id, "worker-" + secrets.token_hex(8),
                tenant_id="tenant-other-001",
            ),
            False,
        )
        self.assertIs(
            await self.assign(
                job_id, "worker-" + secrets.token_hex(8),
                artifact_sha256="d" * 64,
            ),
            False,
        )
        expired_job = await self.create_job(
            lease_expires_at=self.now - timedelta(seconds=1)
        )
        self.assertIs(
            await self.assign(expired_job, "worker-" + secrets.token_hex(8)),
            False,
        )
        count = await self.connection.fetchval(
            """
            SELECT count(*) FROM public.sandbox_broker_worker_assignments
            WHERE job_id = ANY($1::text[])
            """,
            [job_id, expired_job],
        )
        self.assertEqual(count, 0)


    async def test_concurrent_assignment_allows_only_one_worker_for_an_attempt(self):
        job_id = await self.create_job()
        other = await asyncpg.connect(DSN)
        worker_ids = (
            "worker-" + secrets.token_hex(8),
            "worker-" + secrets.token_hex(8),
        )

        async def assign_on(connection, worker_id):
            return await connection.fetchval(
                """
                SELECT public.sandbox_broker_assign_worker(
                    $1, $2, $3, $4, $5, $6, $7, $8, $9
                )
                """,
                job_id, self.supervisor_id, self.token_hash, 7, 1,
                self.tenant_id, self.artifact_sha256, worker_id, self.image_digest,
            )

        try:
            results = await asyncio.gather(
                assign_on(self.connection, worker_ids[0]),
                assign_on(other, worker_ids[1]),
            )
        finally:
            await other.close()

        self.assertEqual(sorted(results), [False, True])
        assigned = await self.connection.fetchrow(
            """
            SELECT assigned_worker_id, assigned_attempt_count
            FROM public.sandbox_broker_jobs
            WHERE job_id = $1
            """,
            job_id,
        )
        self.assertIn(assigned["assigned_worker_id"], worker_ids)
        self.assertEqual(assigned["assigned_attempt_count"], 1)
        history = await self.connection.fetch(
            """
            SELECT worker_id, attempt_count
            FROM public.sandbox_broker_worker_assignments
            WHERE job_id = $1
            """,
            job_id,
        )
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["worker_id"], assigned["assigned_worker_id"])
        self.assertEqual(history[0]["attempt_count"], 1)


    async def test_concurrent_image_revocation_waits_for_assignment_transaction(self):
        job_id = await self.create_job()
        worker_id = "worker-" + secrets.token_hex(8)
        other = await asyncpg.connect(DSN)
        revoke_task = None
        try:
            async with self.connection.transaction():
                self.assertIs(await self.assign(job_id, worker_id), True)
                revoke_pid = await other.fetchval("SELECT pg_backend_pid()")
                revoke_task = asyncio.create_task(
                    other.execute(
                        """
                        UPDATE public.sandbox_broker_runner_image_allowlist
                        SET revoked_at = clock_timestamp()
                        WHERE platform = 'Discord'
                          AND qa_profile = 'discord-offline-v1'
                          AND image_digest = $1
                        """,
                        self.image_digest,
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
                    self.fail("image revocation did not wait for assignment row lock")
                self.assertFalse(revoke_task.done())
            await asyncio.wait_for(revoke_task, timeout=5)
            assignment = await self.connection.fetchrow(
                """
                SELECT assigned_worker_id, assigned_attempt_count
                FROM public.sandbox_broker_jobs
                WHERE job_id = $1
                """,
                job_id,
            )
            self.assertEqual(assignment["assigned_worker_id"], worker_id)
            self.assertEqual(assignment["assigned_attempt_count"], 1)
            revoked = await other.fetchval(
                """
                SELECT revoked_at IS NOT NULL
                FROM public.sandbox_broker_runner_image_allowlist
                WHERE platform = 'Discord'
                  AND qa_profile = 'discord-offline-v1'
                  AND image_digest = $1
                """,
                self.image_digest,
            )
            self.assertIs(revoked, True)
        finally:
            if revoke_task is not None and not revoke_task.done():
                revoke_task.cancel()
                await asyncio.gather(revoke_task, return_exceptions=True)
            await other.close()

    async def test_unapproved_or_revoked_runner_image_is_rejected(self):
        unapproved_job = await self.create_job()
        with self.assertRaises(asyncpg.CheckViolationError):
            await self.assign(
                unapproved_job,
                "worker-" + secrets.token_hex(8),
                image_digest="d" * 64,
            )

        await self.connection.execute(
            """
            UPDATE public.sandbox_broker_runner_image_allowlist
            SET revoked_at = clock_timestamp()
            WHERE platform = 'Discord'
              AND qa_profile = 'discord-offline-v1'
              AND image_digest = $1
            """,
            self.image_digest,
        )
        revoked_job = await self.create_job()
        with self.assertRaises(asyncpg.CheckViolationError):
            await self.assign(
                revoked_job,
                "worker-" + secrets.token_hex(8),
            )

        rows = await self.connection.fetch(
            """
            SELECT assigned_worker_id
            FROM public.sandbox_broker_jobs
            WHERE job_id = ANY($1::text[])
            """,
            [unapproved_job, revoked_job],
        )
        self.assertEqual([row["assigned_worker_id"] for row in rows], [None, None])

    async def test_launch_authorization_rejects_image_revoked_after_assignment(self):
        job_id = await self.create_job()
        worker_id = "worker-" + secrets.token_hex(8)
        self.assertIs(await self.assign(job_id, worker_id), True)

        args = (
            job_id, self.supervisor_id, self.token_hash, 7, 1,
            self.tenant_id, self.artifact_sha256, worker_id, self.image_digest,
        )
        await self.connection.execute("SET ROLE sandbox_broker_supervisor")
        try:
            self.assertIs(
                await self.connection.fetchval(
                    """
                    SELECT public.sandbox_broker_worker_launch_is_authorized(
                        $1, $2, $3, $4, $5, $6, $7, $8, $9
                    )
                    """,
                    *args,
                ),
                True,
            )
            with self.assertRaises(asyncpg.InsufficientPrivilegeError):
                await self.connection.fetch(
                    "SELECT * FROM public.sandbox_broker_runner_image_allowlist"
                )
        finally:
            await self.connection.execute("RESET ROLE")
        await self.connection.execute(
            """
            UPDATE public.sandbox_broker_runner_image_allowlist
            SET revoked_at = clock_timestamp()
            WHERE platform = 'Discord'
              AND qa_profile = 'discord-offline-v1'
              AND image_digest = $1
            """,
            self.image_digest,
        )
        await self.connection.execute("SET ROLE sandbox_broker_supervisor")
        try:
            self.assertIs(
                await self.connection.fetchval(
                    """
                    SELECT public.sandbox_broker_worker_launch_is_authorized(
                        $1, $2, $3, $4, $5, $6, $7, $8, $9
                    )
                    """,
                    *args,
                ),
                False,
            )
        finally:
            await self.connection.execute("RESET ROLE")



    async def test_previous_attempt_assignment_cannot_authorize_or_replace_new_attempt(self):
        job_id = await self.create_job()
        first_worker = "worker-" + secrets.token_hex(8)
        second_worker = "worker-" + secrets.token_hex(8)
        self.assertIs(await self.assign(job_id, first_worker), True)

        # Simulate the broker's next fenced attempt while preserving the old
        # assignment columns, as the claim path does not erase immutable history.
        await self.connection.execute(
            """
            UPDATE public.sandbox_broker_jobs
            SET attempt_count = 2, revision = 8
            WHERE job_id = $1
            """,
            job_id,
        )
        self.assertIs(
            await self.connection.fetchval(
                """
                SELECT public.sandbox_broker_worker_launch_is_authorized(
                    $1, $2, $3, $4, $5, $6, $7, $8, $9
                )
                """,
                job_id, self.supervisor_id, self.token_hash, 8, 2,
                self.tenant_id, self.artifact_sha256, first_worker, self.image_digest,
            ),
            False,
        )
 
        with self.assertRaises(asyncpg.CheckViolationError):
            await self.connection.execute(
                """
                UPDATE public.sandbox_broker_jobs
                SET assigned_worker_id = $2,
                    assigned_attempt_count = 1,
                    runner_image_digest = $3,
                    worker_assigned_at = clock_timestamp()
                WHERE job_id = $1
                """,
                job_id, second_worker, self.image_digest,
            )

        self.assertIs(
            await self.assign(job_id, second_worker, revision=8, attempt=2),
            True,
        )
        current = await self.connection.fetchrow(
            """
            SELECT assigned_worker_id, assigned_attempt_count
            FROM public.sandbox_broker_jobs
            WHERE job_id = $1
            """,
            job_id,
        )
        self.assertEqual(current["assigned_worker_id"], second_worker)
        self.assertEqual(current["assigned_attempt_count"], 2)
        history = await self.connection.fetch(
            """
            SELECT attempt_count, worker_id
            FROM public.sandbox_broker_worker_assignments
            WHERE job_id = $1
            ORDER BY attempt_count
            """,
            job_id,
        )
        self.assertEqual(
            [(row["attempt_count"], row["worker_id"]) for row in history],
            [(1, first_worker), (2, second_worker)],
        )

    async def test_launch_authorization_rejects_stale_or_substituted_execution_identity(self):
        job_id = await self.create_job()
        worker_id = "worker-" + secrets.token_hex(8)
        self.assertIs(await self.assign(job_id, worker_id), True)

        base = (
            job_id, self.supervisor_id, self.token_hash, 7, 1,
            self.tenant_id, self.artifact_sha256, worker_id, self.image_digest,
        )
        invalid_cases = (
            (job_id, self.supervisor_id, self.token_hash, 8, 1,
             self.tenant_id, self.artifact_sha256, worker_id, self.image_digest),
            (job_id, self.supervisor_id, self.token_hash, 7, 2,
             self.tenant_id, self.artifact_sha256, worker_id, self.image_digest),
            (job_id, self.supervisor_id, self.token_hash, 7, 1,
             "tenant-other-001", self.artifact_sha256, worker_id, self.image_digest),
            (job_id, self.supervisor_id, self.token_hash, 7, 1,
             self.tenant_id, "d" * 64, worker_id, self.image_digest),
            (job_id, self.supervisor_id, self.token_hash, 7, 1,
             self.tenant_id, self.artifact_sha256, "worker-" + secrets.token_hex(8), self.image_digest),
            (job_id, self.supervisor_id, self.token_hash, 7, 1,
             self.tenant_id, self.artifact_sha256, worker_id, "d" * 64),
        )
        for args in invalid_cases:
            with self.subTest(args=args):
                self.assertIs(
                    await self.connection.fetchval(
                        """
                        SELECT public.sandbox_broker_worker_launch_is_authorized(
                            $1, $2, $3, $4, $5, $6, $7, $8, $9
                        )
                        """,
                        *args,
                    ),
                    False,
                )

        expired_job = await self.create_job(
            lease_expires_at=self.now - timedelta(seconds=1)
        )
        expired_worker = "worker-" + secrets.token_hex(8)
        # Assignment itself rejects an expired lease; this confirms the launch
        # gate independently remains closed if a formerly live lease expires.
        self.assertIs(await self.assign(expired_job, expired_worker), False)
        self.assertIs(
            await self.connection.fetchval(
                """
                SELECT public.sandbox_broker_worker_launch_is_authorized(
                    $1, $2, $3, $4, $5, $6, $7, $8, $9
                )
                """,
                expired_job, self.supervisor_id, self.token_hash, 7, 1,
                self.tenant_id, self.artifact_sha256, expired_worker, self.image_digest,
            ),
            False,
        )

        await self.connection.execute(
            "UPDATE public.sandbox_broker_jobs SET state = 'FAILED' WHERE job_id = $1",
            job_id,
        )
        self.assertIs(
            await self.connection.fetchval(
                """
                SELECT public.sandbox_broker_worker_launch_is_authorized(
                    $1, $2, $3, $4, $5, $6, $7, $8, $9
                )
                """,
                *base,
            ),
            False,
        )

    async def test_launch_authorization_function_acl_is_supervisor_only(self):
        privileges = await self.connection.fetchrow(
            """
            SELECT
                has_function_privilege(
                    'sandbox_broker_supervisor',
                    'public.sandbox_broker_worker_launch_is_authorized(text,text,text,bigint,integer,text,text,text,text)',
                    'EXECUTE'
                ) AS supervisor_can_execute,
                has_function_privilege(
                    'sandbox_broker_api',
                    'public.sandbox_broker_worker_launch_is_authorized(text,text,text,bigint,integer,text,text,text,text)',
                    'EXECUTE'
                ) AS api_can_execute,
                has_function_privilege(
                    'sandbox_broker_worker',
                    'public.sandbox_broker_worker_launch_is_authorized(text,text,text,bigint,integer,text,text,text,text)',
                    'EXECUTE'
                ) AS worker_can_execute,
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
                        'public.sandbox_broker_worker_launch_is_authorized(text,text,text,bigint,integer,text,text,text,text)'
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
                ) AS has_unexpected_grants
            """
        )
        self.assertIs(privileges["supervisor_can_execute"], True)
        self.assertIs(privileges["api_can_execute"], False)
        self.assertIs(privileges["worker_can_execute"], False)
        self.assertIs(privileges["has_unexpected_grants"], False)

    async def test_worker_identity_cannot_be_reused_across_jobs(self):
        first_job = await self.create_job()
        second_job = await self.create_job()
        worker_id = "worker-" + secrets.token_hex(8)
        self.assertIs(await self.assign(first_job, worker_id), True)
        with self.assertRaises(asyncpg.UniqueViolationError):
            await self.assign(second_job, worker_id)
        second = await self.connection.fetchrow(
            """
            SELECT assigned_worker_id, assigned_attempt_count, runner_image_digest,
                   worker_assigned_at
            FROM public.sandbox_broker_jobs WHERE job_id = $1
            """,
            second_job,
        )
        self.assertIsNone(second["assigned_worker_id"])
        self.assertIsNone(second["assigned_attempt_count"])
        self.assertIsNone(second["runner_image_digest"])
        self.assertIsNone(second["worker_assigned_at"])
        count = await self.connection.fetchval(
            """
            SELECT count(*) FROM public.sandbox_broker_worker_assignments
            WHERE job_id = ANY($1::text[])
            """,
            [first_job, second_job],
        )
        self.assertEqual(count, 1)


    async def test_assignment_history_table_and_function_are_least_privilege(self):
        table = "public.sandbox_broker_worker_assignments"
        owner = await self.connection.fetchrow(
            """
            SELECT
                has_table_privilege(
                    'sandbox_broker_assignment_owner', $1, 'INSERT'
                ) AS can_insert,
                has_table_privilege(
                    'sandbox_broker_assignment_owner', $1, 'SELECT'
                ) AS can_select,
                has_table_privilege(
                    'sandbox_broker_assignment_owner', $1, 'UPDATE'
                ) AS can_update,
                has_table_privilege(
                    'sandbox_broker_assignment_owner', $1, 'DELETE'
                ) AS can_delete
            """,
            table,
        )
        self.assertIs(owner["can_insert"], True)
        self.assertIs(owner["can_select"], False)
        self.assertIs(owner["can_update"], False)
        self.assertIs(owner["can_delete"], False)

        for role in (
            "sandbox_broker_api",
            "sandbox_broker_worker",
            "sandbox_broker_supervisor",
        ):
            privileges = await self.connection.fetchrow(
                """
                SELECT
                    has_table_privilege($1, $2, 'SELECT') AS can_select,
                    has_table_privilege($1, $2, 'INSERT') AS can_insert,
                    has_table_privilege($1, $2, 'UPDATE') AS can_update,
                    has_table_privilege($1, $2, 'DELETE') AS can_delete
                """,
                role,
                table,
            )
            with self.subTest(role=role):
                self.assertEqual(
                    tuple(privileges.values()),
                    (False, False, False, False),
                )

        function = (
            "public.sandbox_broker_assign_worker("
            "text,text,text,bigint,integer,text,text,text,text)"
        )
        function_acl = await self.connection.fetchrow(
            """
            SELECT
                has_function_privilege(
                    'sandbox_broker_supervisor', $1, 'EXECUTE'
                ) AS supervisor_can_execute,
                has_function_privilege(
                    'sandbox_broker_api', $1, 'EXECUTE'
                ) AS api_can_execute,
                has_function_privilege(
                    'sandbox_broker_worker', $1, 'EXECUTE'
                ) AS worker_can_execute
            """,
            function,
        )
        self.assertIs(function_acl["supervisor_can_execute"], True)
        self.assertIs(function_acl["api_can_execute"], False)
        self.assertIs(function_acl["worker_can_execute"], False)

        # The SECURITY DEFINER owner can touch only assignment columns and
        # read the exact lease/identity columns used by the guarded UPDATE.
        job_acl = await self.connection.fetchrow(
            """
            SELECT
                has_table_privilege(
                    'sandbox_broker_assignment_owner',
                    'public.sandbox_broker_jobs', 'SELECT'
                ) AS table_select,
                has_table_privilege(
                    'sandbox_broker_assignment_owner',
                    'public.sandbox_broker_jobs', 'UPDATE'
                ) AS table_update,
                has_column_privilege(
                    'sandbox_broker_assignment_owner',
                    'public.sandbox_broker_jobs', 'lease_token_hash', 'SELECT'
                ) AS can_read_lease_token_hash,
                has_column_privilege(
                    'sandbox_broker_assignment_owner',
                    'public.sandbox_broker_jobs', 'assigned_worker_id', 'SELECT'
                ) AS can_read_assigned_worker_id,
                has_column_privilege(
                    'sandbox_broker_assignment_owner',
                    'public.sandbox_broker_jobs', 'outcome_candidate', 'SELECT'
                ) AS can_read_outcome_candidate,
                has_column_privilege(
                    'sandbox_broker_assignment_owner',
                    'public.sandbox_broker_jobs', 'assigned_worker_id', 'UPDATE'
                ) AS can_update_assignment,
                has_column_privilege(
                    'sandbox_broker_assignment_owner',
                    'public.sandbox_broker_jobs', 'state', 'UPDATE'
                ) AS can_update_state
            """
        )
        self.assertIs(job_acl["table_select"], False)
        self.assertIs(job_acl["table_update"], False)
        self.assertIs(job_acl["can_read_lease_token_hash"], True)
        self.assertIs(job_acl["can_read_assigned_worker_id"], True)
        self.assertIs(job_acl["can_read_outcome_candidate"], False)
        self.assertIs(job_acl["can_update_assignment"], True)
        self.assertIs(job_acl["can_update_state"], False)

        allowlist_acl = await self.connection.fetchrow(
            """
            SELECT
                has_table_privilege(
                    'sandbox_broker_assignment_owner',
                    'public.sandbox_broker_runner_image_allowlist', 'SELECT'
                ) AS can_read_allowlist,
                has_table_privilege(
                    'sandbox_broker_assignment_owner',
                    'public.sandbox_broker_runner_image_allowlist', 'UPDATE'
                ) AS can_update_allowlist,
                has_column_privilege(
                    'sandbox_broker_assignment_owner',
                    'public.sandbox_broker_runner_image_allowlist',
                    'revoked_at', 'UPDATE'
                ) AS can_revoke_image,
                has_function_privilege(
                    'sandbox_broker_assignment_owner',
                    'public.sandbox_broker_runner_image_is_approved_for_assignment(text,text,text)',
                    'EXECUTE'
                ) AS can_check_approved_image,
                has_function_privilege(
                    'sandbox_broker_supervisor',
                    'public.sandbox_broker_runner_image_is_approved_for_assignment(text,text,text)',
                    'EXECUTE'
                ) AS supervisor_can_call_internal_helper
            """
        )
        self.assertIs(allowlist_acl["can_read_allowlist"], False)
        self.assertIs(allowlist_acl["can_update_allowlist"], False)
        self.assertIs(allowlist_acl["can_revoke_image"], False)
        self.assertIs(allowlist_acl["can_check_approved_image"], True)
        self.assertIs(allowlist_acl["supervisor_can_call_internal_helper"], False)

        job_id = await self.create_job()
        worker_id = "worker-" + secrets.token_hex(8)
        self.assertIs(await self.assign(job_id, worker_id), True)
        with self.assertRaises(asyncpg.PostgresError):
            await self.connection.execute(
                """
                UPDATE public.sandbox_broker_worker_assignments
                SET worker_id = $2
                WHERE job_id = $1
                """,
                job_id, "worker-" + secrets.token_hex(8),
            )
        with self.assertRaises(asyncpg.PostgresError):
            await self.connection.execute(
                "DELETE FROM public.sandbox_broker_worker_assignments WHERE job_id = $1",
                job_id,
            )
        with self.assertRaises(asyncpg.PostgresError):
            await self.connection.execute(
                "TRUNCATE public.sandbox_broker_worker_assignments"
            )
        self.assertEqual(
            await self.connection.fetchval(
                "SELECT count(*) FROM public.sandbox_broker_worker_assignments WHERE job_id = $1",
                job_id,
            ),
            1,
        )


if __name__ == "__main__":
    unittest.main()
