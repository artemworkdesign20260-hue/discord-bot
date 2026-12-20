"""Real PostgreSQL integration tests for the sandbox broker store.

Run only against a disposable database using SANDBOX_TEST_DATABASE_URL.
The CI workflow provisions an ephemeral PostgreSQL service container.
"""
import asyncio
import json
import os
import unittest
from datetime import datetime, timezone
from pathlib import Path

from sandbox_broker_postgres import (
    BrokerIdempotencyConflict,
    BrokerJobNotFound,
    BrokerQuotaExceeded,
    BrokerReplayError,
    BrokerRevisionConflict,
    PostgresBrokerStore,
)
from sandbox_broker_protocol import validate_job_request


NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
DATABASE_URL = os.environ.get("SANDBOX_TEST_DATABASE_URL")


def validated_request(
    *,
    job_id="integration-job-1",
    tenant_id="integration-tenant",
    idempotency_key="integration-idem-1",
    request_nonce="integration-nonce-1",
    project_digest="a" * 64,
):
    request = {
        "schema_version": 1,
        "job_id": job_id,
        "tenant_id": tenant_id,
        "idempotency_key": idempotency_key,
        "request_nonce": request_nonce,
        "issued_at": "2026-12-20T11:59:30Z",
        "expires_at": "2026-12-20T12:01:30Z",
        "project_digest": project_digest,
        "criteria_digest": "b" * 64,
        "harness_version": "harness-1",
        "harness_digest": "c" * 64,
        "dsl_version": "1",
        "resource_profile_version": "discord-small-v1",
        "bundle_size_bytes": 1024,
    }
    return validate_job_request(json.dumps(request), now=NOW)


@unittest.skipUnless(DATABASE_URL, "requires disposable SANDBOX_TEST_DATABASE_URL")
class PostgresBrokerIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import asyncpg

        self.pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=8)
        migration = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "20261220_sandbox_broker_jobs.sql"
        ).read_text(encoding="utf-8")
        async with self.pool.acquire() as connection:
            await connection.execute(migration)
            await connection.execute("TRUNCATE TABLE sandbox_broker_jobs")
        self.store = PostgresBrokerStore(self.pool, clock=lambda: NOW)

    async def asyncTearDown(self):
        await self.pool.close()

    async def test_real_insert_and_idempotent_retry(self):
        request = validated_request()
        first, created_first = await self.store.accept_request(request)
        second, created_second = await self.store.accept_request(request)
        self.assertTrue(created_first)
        self.assertFalse(created_second)
        self.assertEqual(first, second)
        async with self.pool.acquire() as connection:
            count = await connection.fetchval("SELECT count(*) FROM sandbox_broker_jobs")
        self.assertEqual(count, 1)

    async def test_real_idempotency_conflict_is_rejected(self):
        await self.store.accept_request(validated_request())
        changed = validated_request(
            job_id="integration-job-2",
            request_nonce="integration-nonce-2",
            project_digest="d" * 64,
        )
        with self.assertRaises(BrokerIdempotencyConflict):
            await self.store.accept_request(changed)

    async def test_real_nonce_unique_constraint_blocks_replay(self):
        await self.store.accept_request(validated_request())
        replay = validated_request(
            job_id="integration-job-2",
            idempotency_key="integration-idem-2",
        )
        with self.assertRaises(BrokerReplayError):
            await self.store.accept_request(replay)

    async def test_concurrent_same_idempotency_creates_exactly_one_job(self):
        request = validated_request()
        results = await asyncio.gather(*[
            self.store.accept_request(request) for _ in range(8)
        ])
        self.assertEqual(sum(1 for _, created in results if created), 1)
        self.assertTrue(all(record == results[0][0] for record, _ in results))
        async with self.pool.acquire() as connection:
            count = await connection.fetchval("SELECT count(*) FROM sandbox_broker_jobs")
        self.assertEqual(count, 1)

    async def test_concurrent_nonce_replay_has_exactly_one_winner(self):
        requests = [
            validated_request(
                job_id=f"integration-job-{index}",
                idempotency_key=f"integration-idem-{index}",
            )
            for index in range(2)
        ]
        results = await asyncio.gather(*[
            self.store.accept_request(request) for request in requests
        ], return_exceptions=True)
        self.assertEqual(sum(1 for item in results if isinstance(item, tuple)), 1)
        self.assertEqual(sum(1 for item in results if isinstance(item, BrokerReplayError)), 1)

    async def test_concurrent_tenant_admission_never_exceeds_quota(self):
        limited = PostgresBrokerStore(
            self.pool, clock=lambda: NOW, max_active_jobs_per_tenant=2
        )
        requests = [
            validated_request(
                job_id=f"quota-job-{index}",
                idempotency_key=f"quota-idem-{index}",
                request_nonce=f"quota-nonce-{index}",
                tenant_id="quota-tenant",
            )
            for index in range(8)
        ]
        results = await asyncio.gather(*[
            limited.accept_request(request) for request in requests
        ], return_exceptions=True)
        self.assertEqual(sum(1 for item in results if isinstance(item, tuple)), 2)
        self.assertEqual(sum(1 for item in results if isinstance(item, BrokerQuotaExceeded)), 6)
        async with self.pool.acquire() as connection:
            count = await connection.fetchval(
                "SELECT count(*) FROM sandbox_broker_jobs WHERE tenant_id = $1",
                "quota-tenant",
            )
        self.assertEqual(count, 2)

    async def test_concurrent_revision_transition_has_one_winner(self):
        await self.store.accept_request(validated_request())
        results = await asyncio.gather(*[
            self.store.transition(
                tenant_id="integration-tenant",
                job_id="integration-job-1",
                next_state="VALIDATING",
                expected_revision=0,
            )
            for _ in range(2)
        ], return_exceptions=True)
        self.assertEqual(sum(1 for item in results if isinstance(item, dict)), 1)
        self.assertEqual(sum(1 for item in results if isinstance(item, BrokerRevisionConflict)), 1)
        stored = await self.store.get_job(
            tenant_id="integration-tenant", job_id="integration-job-1"
        )
        self.assertEqual((stored["state"], stored["revision"]), ("VALIDATING", 1))

    async def test_tenant_scoping_and_database_record_constraint(self):
        await self.store.accept_request(validated_request())
        with self.assertRaises(BrokerJobNotFound):
            await self.store.get_job(
                tenant_id="different-tenant", job_id="integration-job-1"
            )
        import asyncpg

        async with self.pool.acquire() as connection:
            with self.assertRaises(asyncpg.CheckViolationError):
                await connection.execute(
                    """
                    UPDATE sandbox_broker_jobs
                    SET record = jsonb_set(record, '{tenant_id}', '"forged"')
                    WHERE job_id = $1
                    """,
                    "integration-job-1",
                )


if __name__ == "__main__":
    unittest.main()
