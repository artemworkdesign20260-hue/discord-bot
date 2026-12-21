"""Real PostgreSQL integration tests for the sandbox broker store.

Run only against a disposable database using SANDBOX_TEST_DATABASE_URL.
The CI workflow provisions an ephemeral PostgreSQL service container.
"""
import asyncio
import hashlib
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sandbox_broker_postgres import (
    BrokerIdempotencyConflict,
    BrokerCancellationRequested,
    BrokerJobNotFound,
    BrokerLeaseLost,
    BrokerPersistenceError,
    BrokerQuotaExceeded,
    BrokerReplayError,
    BrokerRevisionConflict,
    PostgresBrokerStore,
)
from sandbox_broker_protocol import create_job_record, validate_job_request
from sandbox_broker_provisioner import PostgresBrokerProvisionerClient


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
        worker_migration = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "20261220a_sandbox_broker_worker_procedures.sql"
        ).read_text(encoding="utf-8")
        transition_migration = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "20261220b_sandbox_broker_worker_transition.sql"
        ).read_text(encoding="utf-8")
        cancel_migration = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "20261220c_sandbox_broker_tenant_cancel.sql"
        ).read_text(encoding="utf-8")
        worker_read_validation_migration = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "20261220d_sandbox_broker_worker_read_validation.sql"
        ).read_text(encoding="utf-8")
        supervisor_cleanup_queue_migration = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "20261220e_sandbox_broker_supervisor_cleanup_queue.sql"
        ).read_text(encoding="utf-8")
        supervisor_cleanup_claim_migration = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "20261220f_sandbox_broker_supervisor_cleanup_claim.sql"
        ).read_text(encoding="utf-8")
        resource_evidence_migration = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "20261220g_sandbox_broker_resource_evidence.sql"
        ).read_text(encoding="utf-8")
        provisioning_intent_migration = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "20261220h_sandbox_broker_provisioning_intent.sql"
        ).read_text(encoding="utf-8")
        provisioner_lease_migration = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "20261221a_sandbox_broker_provisioner_lease.sql"
        ).read_text(encoding="utf-8")
        provisioner_retry_migration = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "20261221b_sandbox_broker_provisioner_retry.sql"
        ).read_text(encoding="utf-8")
        provisioner_reconciliation_flag_migration = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "20261221c_sandbox_broker_claim_reconciliation_flag.sql"
        ).read_text(encoding="utf-8")
        provisioner_cancellation_migration = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "20261221d_sandbox_broker_provisioner_cancellation_fence.sql"
        ).read_text(encoding="utf-8")
        provisioner_live_cancellation_read_migration = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "20261221e_sandbox_broker_live_cancellation_read.sql"
        ).read_text(encoding="utf-8")
        cleanup_candidate_immutability_migration = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "20261221f_sandbox_broker_cleanup_candidate_immutability.sql"
        ).read_text(encoding="utf-8")
        cleanup_finalization_journal_migration = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "20261221g_sandbox_broker_cleanup_finalization_journal.sql"
        ).read_text(encoding="utf-8")
        async with self.pool.acquire() as connection:
            await connection.execute(migration)
            await connection.execute(worker_migration)
            await connection.execute(transition_migration)
            await connection.execute(cancel_migration)
            await connection.execute(worker_read_validation_migration)
            await connection.execute(supervisor_cleanup_queue_migration)
            await connection.execute(supervisor_cleanup_claim_migration)
            # Simulate the prior unfenced one-argument lookup during an upgrade.
            await connection.execute("""
                CREATE OR REPLACE FUNCTION public.sandbox_broker_get_cleanup_resource(TEXT)
                RETURNS JSONB LANGUAGE SQL AS $legacy$ SELECT '{}'::jsonb $legacy$
            """)
            await connection.execute(resource_evidence_migration)
            await connection.execute(provisioning_intent_migration)
            await connection.execute(provisioner_lease_migration)
            await connection.execute(provisioner_retry_migration)
            await connection.execute(provisioner_reconciliation_flag_migration)
            await connection.execute(provisioner_cancellation_migration)
            await connection.execute(provisioner_live_cancellation_read_migration)
            await connection.execute(cleanup_candidate_immutability_migration)
            await connection.execute(cleanup_finalization_journal_migration)
            await connection.execute(
                "TRUNCATE TABLE sandbox_broker_cleanup_finalizations, "
                "sandbox_broker_provisioning_intents, "
                "sandbox_broker_provider_observations, "
                "sandbox_broker_resources, sandbox_broker_jobs, "
                "sandbox_broker_tenant_scheduler"
            )
        self.store = PostgresBrokerStore(self.pool, clock=lambda: NOW)

    async def asyncTearDown(self):
        await self.pool.close()

    async def test_provisioning_intent_is_durable_immutable_and_provisioner_scoped(self):
        jobs = [
            ("provision-intent-job-1", "provision-intent-tenant-1"),
            ("provision-intent-job-2", "provision-intent-tenant-2"),
            ("provision-intent-job-3", "provision-intent-tenant-3"),
        ]
        for index, (job_id, tenant_id) in enumerate(jobs, start=1):
            await self.store.accept_request(validated_request(
                job_id=job_id,
                tenant_id=tenant_id,
                idempotency_key=f"provision-intent-admission-{index}",
                request_nonce=f"provision-intent-nonce-{index}",
            ))

        # Advance only the first two jobs to STARTING; the third stays QUEUED.
        for job_id, tenant_id in jobs[:2]:
            claim = await self.store.claim_next(
                worker_id="provision-intent-worker", lease_seconds=60,
            )
            self.assertIsNotNone(claim)
            await self.store.transition_with_lease(
                tenant_id=tenant_id,
                job_id=job_id,
                worker_id="provision-intent-worker",
                lease_token=claim["lease_token"],
                next_state="VALIDATING",
                expected_revision=0,
            )
            await self.store.transition_with_lease(
                tenant_id=tenant_id,
                job_id=job_id,
                worker_id="provision-intent-worker",
                lease_token=claim["lease_token"],
                next_state="STARTING",
                expected_revision=1,
            )

        async with self.pool.acquire() as connection:
            await connection.execute("""
                DO $roles$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles
                        WHERE rolname = 'sandbox_test_provision_intent_provisioner'
                    ) THEN
                        CREATE ROLE sandbox_test_provision_intent_provisioner LOGIN;
                    END IF;
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles
                        WHERE rolname = 'sandbox_test_provision_intent_worker'
                    ) THEN
                        CREATE ROLE sandbox_test_provision_intent_worker LOGIN;
                    END IF;
                END;
                $roles$;
                GRANT sandbox_broker_provisioner
                    TO sandbox_test_provision_intent_provisioner;
                GRANT sandbox_broker_worker
                    TO sandbox_test_provision_intent_worker;
            """)

            await connection.execute(
                "SET SESSION AUTHORIZATION sandbox_test_provision_intent_provisioner"
            )
            try:
                args = (
                    "provision-intent-key-1", jobs[0][0], "provider-intent",
                    "account-intent", "external-idempotency-1",
                    "discord-small-v1", "policy-v1",
                )
                first = await connection.fetchval("""
                    SELECT public.sandbox_broker_record_provisioning_intent(
                        $1, $2, $3, $4, $5, $6, $7
                    )
                """, *args)
                self.assertEqual(first, "provision-intent-key-1")

                replay = await connection.fetchval("""
                    SELECT public.sandbox_broker_record_provisioning_intent(
                        $1, $2, $3, $4, $5, $6, $7
                    )
                """, *args)
                self.assertEqual(replay, first)

                stored = await connection.fetchval("""
                    SELECT public.sandbox_broker_get_provisioning_intent($1)
                """, jobs[0][0])
                stored = json.loads(stored) if isinstance(stored, str) else stored
                self.assertEqual(stored["intent_key"], first)
                self.assertEqual(stored["lifecycle_state"], "INTENT_RECORDED")
                self.assertEqual(stored["revision"], 0)
                self.assertEqual(stored["tenant_id"], jobs[0][1])
                self.assertEqual(stored["resource_profile_version"], "discord-small-v1")

                lease_hash = hashlib.sha256(b"provision-intent-lease").hexdigest()
                claim = await connection.fetchval("""
                    SELECT public.sandbox_broker_claim_provisioning_intent($1, $2, $3)
                """, "provisioner-test-1", lease_hash, 60)
                claim = json.loads(claim) if isinstance(claim, str) else claim
                self.assertEqual(claim["intent_key"], first)
                self.assertEqual(claim["revision"], 1)
                self.assertEqual(claim["attempt_count"], 1)
                self.assertFalse(claim["reconciliation_required"])

                competing_claim = await connection.fetchval("""
                    SELECT public.sandbox_broker_claim_provisioning_intent($1, $2, $3)
                """, "provisioner-test-2", hashlib.sha256(b"other-lease").hexdigest(), 60)
                self.assertIsNone(competing_claim)

                heartbeat = await connection.fetchval("""
                    SELECT public.sandbox_broker_heartbeat_provisioning($1, $2, $3, $4, $5)
                """, jobs[0][0], "provisioner-test-1", lease_hash, claim["revision"], 60)
                self.assertTrue(heartbeat)
                stale_heartbeat = await connection.fetchval("""
                    SELECT public.sandbox_broker_heartbeat_provisioning($1, $2, $3, $4, $5)
                """, jobs[0][0], "provisioner-test-1",
                     hashlib.sha256(b"wrong-lease").hexdigest(), claim["revision"], 60)
                self.assertFalse(stale_heartbeat)

                # Simulate a crashed process: expire its lease using the
                # disposable test database owner, then reclaim the same intent.
                await connection.execute("RESET SESSION AUTHORIZATION")
                await connection.execute("""
                    UPDATE public.sandbox_broker_provisioning_intents
                    SET lease_expires_at = clock_timestamp() - INTERVAL '1 second'
                    WHERE job_id = $1
                """, jobs[0][0])
                await connection.execute(
                    "SET SESSION AUTHORIZATION sandbox_test_provision_intent_provisioner"
                )
                expired_heartbeat = await connection.fetchval("""
                    SELECT public.sandbox_broker_heartbeat_provisioning($1, $2, $3, $4, $5)
                """, jobs[0][0], "provisioner-test-1", lease_hash, claim["revision"], 60)
                self.assertFalse(expired_heartbeat)

                lease_hash_2 = hashlib.sha256(b"provision-intent-lease-reclaimed").hexdigest()
                reclaimed = await connection.fetchval("""
                    SELECT public.sandbox_broker_claim_provisioning_intent($1, $2, $3)
                """, "provisioner-test-2", lease_hash_2, 60)
                reclaimed = json.loads(reclaimed) if isinstance(reclaimed, str) else reclaimed
                self.assertEqual(reclaimed["intent_key"], first)
                self.assertEqual(reclaimed["attempt_count"], 2)
                self.assertEqual(reclaimed["revision"], 2)

                with self.assertRaises(Exception) as old_owner_fenced:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_mark_create_requested($1, $2, $3, $4, $5)
                    """, jobs[0][0], first, "provisioner-test-1", lease_hash, claim["revision"])
                self.assertEqual(
                    getattr(old_owner_fenced.exception, "sqlstate", None), "22023"
                )

                next_revision = await connection.fetchval("""
                    SELECT public.sandbox_broker_mark_create_requested($1, $2, $3, $4, $5)
                """, jobs[0][0], first, "provisioner-test-2", lease_hash_2, reclaimed["revision"])
                self.assertEqual(next_revision, 3)

                stored_after_mark = await connection.fetchval("""
                    SELECT public.sandbox_broker_get_provisioning_intent($1)
                """, jobs[0][0])
                stored_after_mark = (
                    json.loads(stored_after_mark)
                    if isinstance(stored_after_mark, str) else stored_after_mark
                )
                self.assertEqual(
                    stored_after_mark["lifecycle_state"], "CREATE_REQUESTED"
                )
                self.assertEqual(stored_after_mark["revision"], 3)

                with self.assertRaises(Exception) as stale_transition:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_mark_create_requested($1, $2, $3, $4, $5)
                    """, jobs[0][0], first, "provisioner-test-1",
                         hashlib.sha256(b"wrong-lease").hexdigest(), claim["revision"])
                self.assertEqual(
                    getattr(stale_transition.exception, "sqlstate", None), "22023"
                )

                with self.assertRaises(Exception) as changed_replay:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_record_provisioning_intent(
                            $1, $2, $3, $4, $5, $6, $7
                        )
                    """, "different-intent-key", jobs[0][0], "provider-intent",
                         "account-intent", "external-idempotency-1",
                         "discord-small-v1", "policy-v1")
                self.assertEqual(
                    getattr(changed_replay.exception, "sqlstate", None), "22023"
                )

                with self.assertRaises(Exception) as wrong_profile:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_record_provisioning_intent(
                            $1, $2, $3, $4, $5, $6, $7
                        )
                    """, "provision-intent-key-2", jobs[1][0], "provider-intent",
                         "account-intent", "external-idempotency-2",
                         "profile-not-admitted", "policy-v1")
                self.assertEqual(
                    getattr(wrong_profile.exception, "sqlstate", None), "22023"
                )

                with self.assertRaises(Exception) as reused_provider_key:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_record_provisioning_intent(
                            $1, $2, $3, $4, $5, $6, $7
                        )
                    """, "provision-intent-key-2", jobs[1][0], "provider-intent",
                         "account-intent", "external-idempotency-1",
                         "discord-small-v1", "policy-v1")
                self.assertEqual(
                    getattr(reused_provider_key.exception, "sqlstate", None), "23505"
                )

                with self.assertRaises(Exception) as queued_job:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_record_provisioning_intent(
                            $1, $2, $3, $4, $5, $6, $7
                        )
                    """, "provision-intent-key-3", jobs[2][0], "provider-intent",
                         "account-intent", "external-idempotency-3",
                         "discord-small-v1", "policy-v1")
                self.assertEqual(
                    getattr(queued_job.exception, "sqlstate", None), "22023"
                )

                # Exercise the production client against real PostgreSQL while
                # retaining the restricted Provisioner session principal.
                class FixedAcquire:
                    async def __aenter__(self):
                        return connection

                    async def __aexit__(self, exc_type, exc, tb):
                        return False

                class FixedPool:
                    def acquire(self):
                        return FixedAcquire()

                # Defer the earlier CREATE_REQUESTED intent so the client
                # deterministically claims the second, fresh intent below.
                await connection.fetchval("""
                    SELECT public.sandbox_broker_schedule_provisioning_retry(
                        $1, $2, $3, $4, $5, $6, $7
                    )
                """, jobs[0][0], "provisioner-test-2", lease_hash_2,
                     3, 900, "TEST_DEFERRED", False)

                client = PostgresBrokerProvisionerClient(
                    FixedPool(), provisioner_id="provisioner-client"
                )
                client_intent_key = "provision-client-intent-1"
                await client.record_intent(
                    intent_key=client_intent_key,
                    job_id=jobs[1][0],
                    provider="provider-client",
                    account_scope="account-client",
                    idempotency_key="external-idempotency-client",
                    resource_profile_version="discord-small-v1",
                    policy_version="policy-v1",
                )
                client_claim = await client.claim_next(lease_seconds=60)
                self.assertIsNotNone(client_claim)
                self.assertEqual(client_claim["job_id"], jobs[1][0])
                self.assertFalse(client_claim["reconciliation_required"])
                self.assertFalse(client_claim["cancel_requested"])
                client_intent = await client.get_owned_intent(
                    job_id=jobs[1][0],
                    lease_token=client_claim["lease_token"],
                    expected_revision=client_claim["revision"],
                )
                self.assertFalse(client_intent["cancel_requested"])
                self.assertNotIn("lease_token_hash", client_intent)
                self.assertTrue(await client.heartbeat(
                    job_id=jobs[1][0],
                    lease_token=client_claim["lease_token"],
                    expected_revision=client_claim["revision"],
                    lease_seconds=60,
                ))
                client_revision = await client.mark_create_requested(
                    job_id=jobs[1][0],
                    intent_key=client_intent_key,
                    lease_token=client_claim["lease_token"],
                    expected_revision=client_claim["revision"],
                )
                self.assertEqual(client_revision, client_claim["revision"] + 1)
                registered_key = await client.register_resource(
                    resource_key="provider-client/account-client/runtime-client-1",
                    job_id=jobs[1][0],
                    provider="provider-client",
                    account_scope="account-client",
                    resource_id="runtime-client-1",
                    idempotency_key="external-idempotency-client",
                    lease_token=client_claim["lease_token"],
                    expected_revision=client_revision,
                )
                self.assertEqual(
                    registered_key,
                    "provider-client/account-client/runtime-client-1",
                )

                with self.assertRaises(Exception) as provisioner_direct_read:
                    await connection.fetchval(
                        "SELECT count(*) FROM public.sandbox_broker_provisioning_intents"
                    )
                self.assertEqual(
                    getattr(provisioner_direct_read.exception, "sqlstate", None),
                    "42501",
                )
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")

            await connection.execute(
                "SET SESSION AUTHORIZATION sandbox_test_provision_intent_worker"
            )
            try:
                with self.assertRaises(Exception) as worker_read_denied:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_get_provisioning_intent($1)
                    """, jobs[0][0])
                self.assertEqual(
                    getattr(worker_read_denied.exception, "sqlstate", None), "42501"
                )
                with self.assertRaises(Exception) as worker_direct_read:
                    await connection.fetchval(
                        "SELECT count(*) FROM public.sandbox_broker_provisioning_intents"
                    )
                self.assertEqual(
                    getattr(worker_direct_read.exception, "sqlstate", None), "42501"
                )
                with self.assertRaises(Exception) as worker_write_denied:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_record_provisioning_intent(
                            $1, $2, $3, $4, $5, $6, $7
                        )
                    """, "worker-forged-intent", jobs[0][0], "provider-intent",
                         "account-intent", "worker-idempotency",
                         "discord-small-v1", "policy-v1")
                self.assertEqual(
                    getattr(worker_write_denied.exception, "sqlstate", None), "42501"
                )
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")

            count = await connection.fetchval(
                "SELECT count(*) FROM public.sandbox_broker_provisioning_intents"
            )
            self.assertEqual(count, 2)
            resource_count = await connection.fetchval(
                "SELECT count(*) FROM public.sandbox_broker_resources"
            )
            self.assertEqual(resource_count, 1)
            client_lifecycle = await connection.fetchval(
                "SELECT lifecycle_state FROM public.sandbox_broker_provisioning_intents WHERE job_id = $1",
                jobs[1][0],
            )
            self.assertEqual(client_lifecycle, "RESOURCE_IDENTIFIED")

    async def test_provisioner_retry_is_fenced_bounded_and_durable(self):
        await self.store.accept_request(validated_request(
            job_id="provision-retry-job",
            tenant_id="provision-retry-tenant",
            idempotency_key="provision-retry-admission",
            request_nonce="provision-retry-nonce",
        ))
        worker_claim = await self.store.claim_next(
            worker_id="provision-retry-worker", lease_seconds=60,
        )
        await self.store.transition_with_lease(
            tenant_id="provision-retry-tenant",
            job_id="provision-retry-job",
            worker_id="provision-retry-worker",
            lease_token=worker_claim["lease_token"],
            next_state="VALIDATING",
            expected_revision=0,
        )
        await self.store.transition_with_lease(
            tenant_id="provision-retry-tenant",
            job_id="provision-retry-job",
            worker_id="provision-retry-worker",
            lease_token=worker_claim["lease_token"],
            next_state="STARTING",
            expected_revision=1,
        )

        async with self.pool.acquire() as connection:
            await connection.execute("""
                DO $roles$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles
                        WHERE rolname = 'sandbox_test_provision_retry'
                    ) THEN
                        CREATE ROLE sandbox_test_provision_retry LOGIN;
                    END IF;
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles
                        WHERE rolname = 'sandbox_test_provision_retry_worker'
                    ) THEN
                        CREATE ROLE sandbox_test_provision_retry_worker LOGIN;
                    END IF;
                END;
                $roles$;
                GRANT sandbox_broker_provisioner TO sandbox_test_provision_retry;
                GRANT sandbox_broker_worker TO sandbox_test_provision_retry_worker;
            """)
            await connection.execute(
                "SET SESSION AUTHORIZATION sandbox_test_provision_retry"
            )
            try:
                intent_key = await connection.fetchval("""
                    SELECT public.sandbox_broker_record_provisioning_intent(
                        $1, $2, $3, $4, $5, $6, $7
                    )
                """, "provision-retry-intent", "provision-retry-job",
                     "provider-retry", "account-retry", "provider-retry-key",
                     "discord-small-v1", "policy-retry")
                token_hash = hashlib.sha256(b"provision-retry-token").hexdigest()
                claim = await connection.fetchval("""
                    SELECT public.sandbox_broker_claim_provisioning_intent($1, $2, $3)
                """, "provision-retry-owner", token_hash, 60)
                claim = json.loads(claim) if isinstance(claim, str) else claim
                self.assertEqual(claim["revision"], 1)
                self.assertFalse(claim["reconciliation_required"])

                scheduled = await connection.fetchval("""
                    SELECT public.sandbox_broker_schedule_provisioning_retry(
                        $1, $2, $3, $4, $5, $6, $7
                    )
                """, "provision-retry-job", "provision-retry-owner",
                     token_hash, claim["revision"], 60, "PROVIDER_RATE_LIMIT", False)
                scheduled = json.loads(scheduled) if isinstance(scheduled, str) else scheduled
                self.assertEqual(scheduled["intent_key"], intent_key)
                self.assertEqual(scheduled["revision"], 2)
                self.assertFalse(scheduled["manual_review_required"])
                self.assertEqual(scheduled["lifecycle_state"], "INTENT_RECORDED")
                self.assertEqual(scheduled["last_error_code"], "PROVIDER_RATE_LIMIT")

                with self.assertRaises(Exception) as stale_lease:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_schedule_provisioning_retry(
                            $1, $2, $3, $4, $5, $6, $7
                        )
                    """, "provision-retry-job", "provision-retry-owner",
                         token_hash, claim["revision"], 60, "RETRY_STALE", False)
                self.assertEqual(
                    getattr(stale_lease.exception, "sqlstate", None), "22023"
                )

                with self.assertRaises(Exception) as invalid_delay:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_schedule_provisioning_retry(
                            $1, $2, $3, $4, $5, $6, $7
                        )
                    """, "provision-retry-job", "provision-retry-owner",
                         token_hash, scheduled["revision"], 901, "BAD_DELAY", False)
                self.assertEqual(
                    getattr(invalid_delay.exception, "sqlstate", None), "22023"
                )

                with self.assertRaises(Exception) as invalid_error_code:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_schedule_provisioning_retry(
                            $1, $2, $3, $4, $5, $6, $7
                        )
                    """, "provision-retry-job", "provision-retry-owner",
                         token_hash, scheduled["revision"], 60, "provider secret: abc", False)
                self.assertEqual(
                    getattr(invalid_error_code.exception, "sqlstate", None), "22023"
                )

                await connection.execute(
                    "SET SESSION AUTHORIZATION sandbox_test_provision_retry_worker"
                )
                with self.assertRaises(Exception) as worker_denied:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_schedule_provisioning_retry(
                            $1, $2, $3, $4, $5, $6, $7
                        )
                    """, "provision-retry-job", "provision-retry-owner",
                         token_hash, scheduled["revision"], 60, "WORKER_FORGED", False)
                self.assertEqual(
                    getattr(worker_denied.exception, "sqlstate", None), "42501"
                )
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")

            stored = await connection.fetchrow("""
                SELECT lifecycle_state, revision, attempt_count, next_attempt_at,
                       manual_review_required, last_error_code, lease_owner,
                       lease_token_hash, lease_expires_at, lease_deadline_at
                FROM public.sandbox_broker_provisioning_intents
                WHERE job_id = $1
            """, "provision-retry-job")
            self.assertEqual(stored["lifecycle_state"], "INTENT_RECORDED")
            self.assertEqual(stored["revision"], 2)
            self.assertEqual(stored["attempt_count"], 1)
            self.assertGreaterEqual(
                stored["next_attempt_at"],
                datetime.now(timezone.utc) + timedelta(seconds=58),
            )
            self.assertFalse(stored["manual_review_required"])
            self.assertEqual(stored["last_error_code"], "PROVIDER_RATE_LIMIT")
            self.assertIsNone(stored["lease_owner"])
            self.assertIsNone(stored["lease_token_hash"])
            self.assertIsNone(stored["lease_expires_at"])
            self.assertIsNone(stored["lease_deadline_at"])

            await connection.execute(
                "SET SESSION AUTHORIZATION sandbox_test_provision_retry"
            )
            try:
                not_due = await connection.fetchval("""
                    SELECT public.sandbox_broker_claim_provisioning_intent($1, $2, $3)
                """, "provision-retry-owner-2",
                     hashlib.sha256(b"provision-retry-token-2").hexdigest(), 60)
                self.assertIsNone(not_due)
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")

    async def test_provisioner_retry_preserves_create_requested_and_quarantines_exhausted(self):
        await self.store.accept_request(validated_request(
            job_id="provision-retry-unknown-job",
            tenant_id="provision-retry-unknown-tenant",
            idempotency_key="provision-retry-unknown-admission",
            request_nonce="provision-retry-unknown-nonce",
        ))
        worker_claim = await self.store.claim_next(
            worker_id="provision-retry-unknown-worker", lease_seconds=60,
        )
        await self.store.transition_with_lease(
            tenant_id="provision-retry-unknown-tenant",
            job_id="provision-retry-unknown-job",
            worker_id="provision-retry-unknown-worker",
            lease_token=worker_claim["lease_token"],
            next_state="VALIDATING",
            expected_revision=0,
        )
        await self.store.transition_with_lease(
            tenant_id="provision-retry-unknown-tenant",
            job_id="provision-retry-unknown-job",
            worker_id="provision-retry-unknown-worker",
            lease_token=worker_claim["lease_token"],
            next_state="STARTING",
            expected_revision=1,
        )

        async with self.pool.acquire() as connection:
            await connection.execute("""
                DO $roles$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles
                        WHERE rolname = 'sandbox_test_provision_retry_unknown'
                    ) THEN
                        CREATE ROLE sandbox_test_provision_retry_unknown LOGIN;
                    END IF;
                END;
                $roles$;
                GRANT sandbox_broker_provisioner
                    TO sandbox_test_provision_retry_unknown;
            """)
            await connection.execute(
                "SET SESSION AUTHORIZATION sandbox_test_provision_retry_unknown"
            )
            try:
                await connection.fetchval("""
                    SELECT public.sandbox_broker_record_provisioning_intent(
                        $1, $2, $3, $4, $5, $6, $7
                    )
                """, "provision-retry-unknown-intent", "provision-retry-unknown-job",
                     "provider-retry", "account-retry", "provider-retry-unknown-key",
                     "discord-small-v1", "policy-retry")
                await connection.execute("RESET SESSION AUTHORIZATION")
                await connection.execute("""
                    UPDATE public.sandbox_broker_provisioning_intents
                    SET attempt_limit = 1
                    WHERE job_id = $1
                """, "provision-retry-unknown-job")
                await connection.execute(
                    "SET SESSION AUTHORIZATION sandbox_test_provision_retry_unknown"
                )
                token_hash = hashlib.sha256(b"provision-retry-unknown-token").hexdigest()
                claim = await connection.fetchval("""
                    SELECT public.sandbox_broker_claim_provisioning_intent($1, $2, $3)
                """, "provision-retry-unknown-owner", token_hash, 60)
                claim = json.loads(claim) if isinstance(claim, str) else claim
                self.assertFalse(claim["reconciliation_required"])
                next_revision = await connection.fetchval("""
                    SELECT public.sandbox_broker_mark_create_requested($1, $2, $3, $4, $5)
                """, "provision-retry-unknown-job", "provision-retry-unknown-intent",
                     "provision-retry-unknown-owner", token_hash, claim["revision"])
                scheduled = await connection.fetchval("""
                    SELECT public.sandbox_broker_schedule_provisioning_retry(
                        $1, $2, $3, $4, $5, $6, $7
                    )
                """, "provision-retry-unknown-job", "provision-retry-unknown-owner",
                     token_hash, next_revision, 60, "PROVIDER_OUTCOME_UNKNOWN", False)
                scheduled = json.loads(scheduled) if isinstance(scheduled, str) else scheduled
                self.assertEqual(scheduled["lifecycle_state"], "CREATE_REQUESTED")
                self.assertTrue(scheduled["manual_review_required"])
                self.assertEqual(scheduled["last_error_code"], "PROVIDER_OUTCOME_UNKNOWN")
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")

            stored = await connection.fetchrow("""
                SELECT lifecycle_state, manual_review_required, last_error_code,
                       lease_owner, lease_token_hash
                FROM public.sandbox_broker_provisioning_intents
                WHERE job_id = $1
            """, "provision-retry-unknown-job")
            self.assertEqual(stored["lifecycle_state"], "CREATE_REQUESTED")
            self.assertTrue(stored["manual_review_required"])
            self.assertEqual(stored["last_error_code"], "PROVIDER_OUTCOME_UNKNOWN")
            self.assertIsNone(stored["lease_owner"])
            self.assertIsNone(stored["lease_token_hash"])

    async def test_provisioner_registration_rejects_wrong_job_state_and_reused_idempotency(self):
        # Two jobs reach STARTING and one remains QUEUED. Resource registration
        # must consume a durable create-requested intent; a queued job or a
        # second job without its own matching intent cannot register a resource.
        jobs = [
            ("resource-guard-job-1", "resource-guard-tenant-1"),
            ("resource-guard-job-2", "resource-guard-tenant-2"),
            ("resource-guard-job-3", "resource-guard-tenant-3"),
        ]
        for index, (job_id, tenant_id) in enumerate(jobs, start=1):
            await self.store.accept_request(validated_request(
                job_id=job_id,
                tenant_id=tenant_id,
                idempotency_key=f"resource-guard-idem-{index}",
                request_nonce=f"resource-guard-nonce-{index}",
            ))

        for job_id, tenant_id in jobs[:2]:
            claim = await self.store.claim_next(
                worker_id="resource-guard-worker", lease_seconds=60,
            )
            self.assertIsNotNone(claim)
            await self.store.transition_with_lease(
                tenant_id=tenant_id,
                job_id=job_id,
                worker_id="resource-guard-worker",
                lease_token=claim["lease_token"],
                next_state="VALIDATING",
                expected_revision=0,
            )
            await self.store.transition_with_lease(
                tenant_id=tenant_id,
                job_id=job_id,
                worker_id="resource-guard-worker",
                lease_token=claim["lease_token"],
                next_state="STARTING",
                expected_revision=1,
            )

        async with self.pool.acquire() as connection:
            await connection.execute("""
                DO $roles$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles
                        WHERE rolname = 'sandbox_test_resource_guard_provisioner'
                    ) THEN
                        CREATE ROLE sandbox_test_resource_guard_provisioner LOGIN;
                    END IF;
                END;
                $roles$;
                GRANT sandbox_broker_provisioner
                    TO sandbox_test_resource_guard_provisioner;
            """)
            await connection.execute(
                "SET SESSION AUTHORIZATION sandbox_test_resource_guard_provisioner"
            )
            try:
                intent_key = await connection.fetchval("""
                    SELECT public.sandbox_broker_record_provisioning_intent(
                        $1, $2, $3, $4, $5, $6, $7
                    )
                """, "resource-guard-intent-1", jobs[0][0], "provider-guard",
                     "account-guard", "shared-provider-key",
                     "discord-small-v1", "policy-guard")
                lease_hash = hashlib.sha256(b"resource-guard-lease-1").hexdigest()
                claim = await connection.fetchval("""
                    SELECT public.sandbox_broker_claim_provisioning_intent($1, $2, $3)
                """, "resource-guard-provisioner", lease_hash, 60)
                claim = json.loads(claim) if isinstance(claim, str) else claim
                await connection.fetchval("""
                    SELECT public.sandbox_broker_mark_create_requested($1, $2, $3, $4, $5)
                """, jobs[0][0], intent_key, "resource-guard-provisioner",
                     lease_hash, claim["revision"])
                current_revision = claim["revision"] + 1
                first = await connection.fetchval("""
                    SELECT public.sandbox_broker_register_resource(
                        $1, $2, $3, $4, $5, $6, $7, $8, $9
                    )
                """, "resource-guard-key-1", jobs[0][0], "provider-guard",
                     "account-guard", "runtime-guard-1", "shared-provider-key",
                     "resource-guard-provisioner", lease_hash, current_revision)
                self.assertEqual(first, "resource-guard-key-1")

                with self.assertRaises(Exception) as reused_key:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_register_resource(
                            $1, $2, $3, $4, $5, $6, $7, $8, $9
                        )
                    """, "resource-guard-key-2", jobs[1][0], "provider-guard",
                         "account-guard", "runtime-guard-2", "shared-provider-key",
                         "resource-guard-provisioner", lease_hash, current_revision)
                self.assertEqual(
                    getattr(reused_key.exception, "sqlstate", None), "22023"
                )

                with self.assertRaises(Exception) as queued_job:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_register_resource(
                            $1, $2, $3, $4, $5, $6, $7, $8, $9
                        )
                    """, "resource-guard-key-3", jobs[2][0], "provider-guard",
                         "account-guard", "runtime-guard-3", "queued-provider-key",
                         "resource-guard-provisioner", lease_hash, current_revision)
                self.assertEqual(
                    getattr(queued_job.exception, "sqlstate", None), "22023"
                )
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")

            stored = await connection.fetch("""
                SELECT job_id, resource_id, idempotency_key
                FROM public.sandbox_broker_resources
                ORDER BY job_id
            """)
            self.assertEqual(
                [(row["job_id"], row["resource_id"], row["idempotency_key"])
                 for row in stored],
                [(jobs[0][0], "runtime-guard-1", "shared-provider-key")],
            )

    async def test_resource_identity_and_observations_are_role_scoped_and_durable(self):
        async with self.pool.acquire() as connection:
            legacy_lookup = await connection.fetchval(
                "SELECT to_regprocedure('public.sandbox_broker_get_cleanup_resource(text)')"
            )
            fenced_lookup = await connection.fetchval(
                "SELECT to_regprocedure('public.sandbox_broker_get_cleanup_resource(text,text,text,bigint)')"
            )
            self.assertIsNone(legacy_lookup)
            self.assertIsNotNone(fenced_lookup)

        # Register while the job is STARTING, then hand it to cleanup. The
        # resource identity must survive that transition for supervisor use.
        request = validated_request(
            job_id="resource-evidence-job",
            tenant_id="resource-evidence-tenant",
            idempotency_key="resource-evidence-idem",
            request_nonce="resource-evidence-nonce",
        )
        await self.store.accept_request(request)
        claim = await self.store.claim_next(
            worker_id="resource-evidence-worker", lease_seconds=60,
        )
        await self.store.transition_with_lease(
            tenant_id="resource-evidence-tenant",
            job_id="resource-evidence-job",
            worker_id="resource-evidence-worker",
            lease_token=claim["lease_token"],
            next_state="VALIDATING",
            expected_revision=0,
        )
        await self.store.transition_with_lease(
            tenant_id="resource-evidence-tenant",
            job_id="resource-evidence-job",
            worker_id="resource-evidence-worker",
            lease_token=claim["lease_token"],
            next_state="STARTING",
            expected_revision=1,
        )

        async with self.pool.acquire() as connection:
            await connection.execute("""
                DO $roles$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles
                        WHERE rolname = 'sandbox_test_resource_provisioner'
                    ) THEN
                        CREATE ROLE sandbox_test_resource_provisioner LOGIN;
                    END IF;
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles
                        WHERE rolname = 'sandbox_test_resource_supervisor'
                    ) THEN
                        CREATE ROLE sandbox_test_resource_supervisor LOGIN;
                    END IF;
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles
                        WHERE rolname = 'sandbox_test_resource_worker'
                    ) THEN
                        CREATE ROLE sandbox_test_resource_worker LOGIN;
                    END IF;
                END;
                $roles$;
                GRANT sandbox_broker_provisioner
                    TO sandbox_test_resource_provisioner;
                GRANT sandbox_broker_supervisor
                    TO sandbox_test_resource_supervisor;
                GRANT sandbox_broker_worker
                    TO sandbox_test_resource_worker;
            """)

            try:
                await connection.execute(
                    "SET SESSION AUTHORIZATION sandbox_test_resource_provisioner"
                )
                intent_key = await connection.fetchval("""
                    SELECT public.sandbox_broker_record_provisioning_intent(
                        $1, $2, $3, $4, $5, $6, $7
                    )
                """, "resource-evidence-intent", "resource-evidence-job",
                     "provider-test", "account-test-1", "idempotency-resource-1",
                     "discord-small-v1", "policy-resource-evidence")
                lease_hash = hashlib.sha256(b"resource-evidence-lease").hexdigest()
                provisioner_claim = await connection.fetchval("""
                    SELECT public.sandbox_broker_claim_provisioning_intent($1, $2, $3)
                """, "resource-evidence-provisioner", lease_hash, 60)
                provisioner_claim = json.loads(provisioner_claim) if isinstance(provisioner_claim, str) else provisioner_claim
                await connection.fetchval("""
                    SELECT public.sandbox_broker_mark_create_requested($1, $2, $3, $4, $5)
                """, "resource-evidence-job", intent_key, "resource-evidence-provisioner",
                     lease_hash, provisioner_claim["revision"])

                # Expire the first attempt after the provider request was marked.
                # Its late response must be rejected after a second Provisioner claims it.
                await connection.execute("RESET SESSION AUTHORIZATION")
                await connection.execute("""
                    UPDATE public.sandbox_broker_provisioning_intents
                    SET lease_expires_at = clock_timestamp() - INTERVAL '1 second'
                    WHERE job_id = $1
                """, "resource-evidence-job")
                await connection.execute(
                    "SET SESSION AUTHORIZATION sandbox_test_resource_provisioner"
                )
                reclaimed_hash = hashlib.sha256(
                    b"resource-evidence-reclaimed-lease"
                ).hexdigest()
                reclaimed_claim = await connection.fetchval("""
                    SELECT public.sandbox_broker_claim_provisioning_intent($1, $2, $3)
                """, "resource-evidence-provisioner-2", reclaimed_hash, 60)
                reclaimed_claim = (
                    json.loads(reclaimed_claim)
                    if isinstance(reclaimed_claim, str) else reclaimed_claim
                )
                self.assertEqual(reclaimed_claim["lifecycle_state"], "CREATE_REQUESTED")
                self.assertEqual(reclaimed_claim["attempt_count"], 2)
                self.assertTrue(reclaimed_claim["reconciliation_required"])

                with self.assertRaises(Exception) as old_attempt_registration:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_register_resource(
                            $1, $2, $3, $4, $5, $6, $7, $8, $9
                        )
                    """, "resource-key-old", "resource-evidence-job", "provider-test",
                         "account-test-1", "runtime-old", "idempotency-resource-1",
                         "resource-evidence-provisioner", lease_hash,
                         provisioner_claim["revision"] + 1)
                self.assertEqual(
                    getattr(old_attempt_registration.exception, "sqlstate", None),
                    "22023",
                )

                resource_key = await connection.fetchval("""
                    SELECT public.sandbox_broker_register_resource(
                        $1, $2, $3, $4, $5, $6, $7, $8, $9
                    )
                """, "resource-key-1", "resource-evidence-job", "provider-test",
                     "account-test-1", "runtime-123", "idempotency-resource-1",
                     "resource-evidence-provisioner-2", reclaimed_hash,
                     reclaimed_claim["revision"])
                self.assertEqual(resource_key, "resource-key-1")
                intent_state = await connection.fetchval("""
                    SELECT public.sandbox_broker_get_provisioning_intent($1)
                """, "resource-evidence-job")
                intent_state = (
                    json.loads(intent_state)
                    if isinstance(intent_state, str) else intent_state
                )
                self.assertEqual(
                    intent_state["lifecycle_state"], "RESOURCE_IDENTIFIED"
                )
                self.assertEqual(intent_state["revision"], 4)

                with self.assertRaises(Exception) as stale_replay:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_register_resource(
                            $1, $2, $3, $4, $5, $6, $7, $8, $9
                        )
                    """, "resource-key-1", "resource-evidence-job", "provider-test",
                         "account-test-1", "runtime-123", "idempotency-resource-1",
                         "resource-evidence-provisioner", lease_hash, provisioner_claim["revision"] + 1)
                self.assertEqual(
                    getattr(stale_replay.exception, "sqlstate", None), "22023"
                )

                with self.assertRaises(Exception) as changed_replay:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_register_resource(
                            $1, $2, $3, $4, $5, $6, $7, $8, $9
                        )
                    """, "resource-key-1", "resource-evidence-job", "provider-test",
                         "account-test-2", "runtime-123", "idempotency-resource-1",
                         "resource-evidence-provisioner", lease_hash, provisioner_claim["revision"] + 1)
                self.assertEqual(
                    getattr(changed_replay.exception, "sqlstate", None), "22023"
                )
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")

            # A worker cannot register provider identity, even with valid data.
            await connection.execute(
                "SET SESSION AUTHORIZATION sandbox_test_resource_worker"
            )
            try:
                with self.assertRaises(Exception) as worker_denied:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_register_resource(
                            $1, $2, $3, $4, $5, $6, $7, $8, $9
                        )
                    """, "worker-resource-key", "resource-evidence-job",
                         "provider-test", "account-test-1", "runtime-456",
                         "worker-idempotency", "resource-evidence-provisioner",
                         hashlib.sha256(b"worker-lease").hexdigest(), 1)
                self.assertEqual(
                    getattr(worker_denied.exception, "sqlstate", None), "42501"
                )
                with self.assertRaises(Exception) as worker_read_denied:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_get_cleanup_resource($1, $2, $3, $4)
                    """, "resource-evidence-job", "resource-supervisor", "a" * 64, 1)
                self.assertEqual(
                    getattr(worker_read_denied.exception, "sqlstate", None), "42501"
                )
                # Worker principals must not inspect provider resource identities
                # or provisioning intents through direct table access.
                with self.assertRaises(Exception) as worker_resource_table_denied:
                    await connection.fetchval(
                        "SELECT resource_id FROM public.sandbox_broker_resources "
                        "WHERE job_id = $1",
                        "resource-evidence-job",
                    )
                self.assertEqual(
                    getattr(worker_resource_table_denied.exception, "sqlstate", None),
                    "42501",
                )
                with self.assertRaises(Exception) as worker_intent_table_denied:
                    await connection.fetchval(
                        "SELECT intent_key FROM public.sandbox_broker_provisioning_intents "
                        "WHERE job_id = $1",
                        "resource-evidence-job",
                    )
                self.assertEqual(
                    getattr(worker_intent_table_denied.exception, "sqlstate", None),
                    "42501",
                )
                with self.assertRaises(Exception) as worker_termination_denied:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_request_resource_termination(
                            $1, $2, $3, $4, $5, $6
                        )
                    """, "resource-evidence-job", "resource-key-1", 0,
                         "resource-supervisor", "a" * 64, 1)
                self.assertEqual(
                    getattr(worker_termination_denied.exception, "sqlstate", None),
                    "42501",
                )
                with self.assertRaises(Exception) as worker_observation_denied:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_record_provider_observation(
                            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12,
                            $13, $14, $15
                        )
                    """, "resource-key-1", "resource-evidence-job", "provider-test",
                         "account-test-1", "runtime-123", "TERMINATED", NOW, True,
                         "worker-forged-proof", "a" * 64, "adapter-1", "policy-1",
                         "resource-supervisor", "b" * 64, 1)
                self.assertEqual(
                    getattr(worker_observation_denied.exception, "sqlstate", None),
                    "42501",
                )
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")

            # Only the trusted supervisor may append observations after handoff.
            await self.store.transition_with_lease(
                tenant_id="resource-evidence-tenant",
                job_id="resource-evidence-job",
                worker_id="resource-evidence-worker",
                lease_token=claim["lease_token"],
                next_state="CLEANUP_PENDING",
                expected_revision=2,
                outcome_candidate="FAIL",
            )

            await connection.execute(
                "SET SESSION AUTHORIZATION sandbox_test_resource_supervisor"
            )
            try:
                lease_hash = "b" * 64
                claim = await connection.fetchval("""
                    SELECT public.sandbox_broker_claim_cleanup($1, $2, $3)
                """, "resource-supervisor", lease_hash, 60)
                claim = json.loads(claim) if isinstance(claim, str) else claim
                self.assertEqual(claim["job_id"], "resource-evidence-job")
                cleanup_revision = claim["cleanup_revision"]

                with self.assertRaises(Exception) as wrong_resource_read_token:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_get_cleanup_resource($1, $2, $3, $4)
                    """, "resource-evidence-job", "resource-supervisor",
                         "c" * 64, cleanup_revision)
                self.assertEqual(
                    getattr(wrong_resource_read_token.exception, "sqlstate", None),
                    "22023",
                )
                with self.assertRaises(Exception) as stale_resource_read_revision:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_get_cleanup_resource($1, $2, $3, $4)
                    """, "resource-evidence-job", "resource-supervisor",
                         lease_hash, cleanup_revision + 1)
                self.assertEqual(
                    getattr(stale_resource_read_revision.exception, "sqlstate", None),
                    "22023",
                )

                resource_json = await connection.fetchval("""
                    SELECT public.sandbox_broker_get_cleanup_resource($1, $2, $3, $4)
                """, "resource-evidence-job", "resource-supervisor",
                     lease_hash, cleanup_revision)
                resource_record = (
                    json.loads(resource_json)
                    if isinstance(resource_json, str)
                    else resource_json
                )
                self.assertEqual(
                    {
                        "resource_key": resource_record["resource_key"],
                        "job_id": resource_record["job_id"],
                        "provider": resource_record["provider"],
                        "account_scope": resource_record["account_scope"],
                        "resource_id": resource_record["resource_id"],
                        "idempotency_key": resource_record["idempotency_key"],
                        "lifecycle_state": resource_record["lifecycle_state"],
                        "revision": resource_record["revision"],
                    },
                    {
                        "resource_key": "resource-key-1",
                        "job_id": "resource-evidence-job",
                        "provider": "provider-test",
                        "account_scope": "account-test-1",
                        "resource_id": "runtime-123",
                        "idempotency_key": "idempotency-resource-1",
                        "lifecycle_state": "ACTIVE",
                        "revision": 0,
                    },
                )
                # A supervisor records intent with a revision-fenced CAS. Replaying
                # the old revision cannot change the lifecycle a second time.
                # Termination intent is fenced by this live supervisor lease.

                # Authoritative termination evidence is invalid until intent
                # has been durably recorded for this exact resource.
                with self.assertRaises(Exception) as premature_absence:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_record_provider_observation(
                            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15
                        )
                    """, "resource-key-1", "resource-evidence-job", "provider-test",
                         "account-test-1", "runtime-123", "ABSENT", NOW, True,
                         "request-premature", "a" * 64, "adapter-1", "policy-1",
                         "resource-supervisor", lease_hash, cleanup_revision)
                self.assertEqual(
                    getattr(premature_absence.exception, "sqlstate", None), "22023"
                )

                requested = await connection.fetchval("""
                    SELECT public.sandbox_broker_request_resource_termination(
                        $1, $2, $3, $4, $5, $6
                    )
                """, "resource-evidence-job", "resource-key-1", 0,
                     "resource-supervisor", lease_hash, cleanup_revision)
                stale_resource_replay = await connection.fetchval("""
                    SELECT public.sandbox_broker_request_resource_termination(
                        $1, $2, $3, $4, $5, $6
                    )
                """, "resource-evidence-job", "resource-key-1", 0,
                     "resource-supervisor", lease_hash, cleanup_revision)
                stale_token_replay = await connection.fetchval("""
                    SELECT public.sandbox_broker_request_resource_termination(
                        $1, $2, $3, $4, $5, $6
                    )
                """, "resource-evidence-job", "resource-key-1", 0,
                     "resource-supervisor", "c" * 64, cleanup_revision)
                stale_lease_revision = await connection.fetchval("""
                    SELECT public.sandbox_broker_request_resource_termination(
                        $1, $2, $3, $4, $5, $6
                    )
                """, "resource-evidence-job", "resource-key-1", 0,
                     "resource-supervisor", lease_hash, cleanup_revision + 1)
                self.assertIs(requested, True)
                self.assertIs(stale_resource_replay, False)
                self.assertIs(stale_token_replay, False)
                self.assertIs(stale_lease_revision, False)

                resource_after_request = await connection.fetchval("""
                    SELECT public.sandbox_broker_get_cleanup_resource($1, $2, $3, $4)
                """, "resource-evidence-job", "resource-supervisor",
                     lease_hash, cleanup_revision)
                resource_after_request = (
                    json.loads(resource_after_request)
                    if isinstance(resource_after_request, str)
                    else resource_after_request
                )
                self.assertEqual(
                    resource_after_request["lifecycle_state"],
                    "TERMINATION_REQUESTED",
                )
                self.assertEqual(resource_after_request["revision"], 1)

                with self.assertRaises(Exception) as invalid_observation_status:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_record_provider_observation(
                            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12,
                            $13, $14, $15
                        )
                    """, "resource-key-1", "resource-evidence-job", "provider-test",
                         "account-test-1", "runtime-123", "TERMINATING_SOON", NOW,
                         False, "request-invalid-status", "2" * 64, "adapter-1",
                         "policy-1", "resource-supervisor", lease_hash, cleanup_revision)
                self.assertEqual(
                    getattr(invalid_observation_status.exception, "sqlstate", None),
                    "22023",
                )

                with self.assertRaises(Exception) as future_observation:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_record_provider_observation(
                            $1, $2, $3, $4, $5, $6, $7::timestamptz + INTERVAL '1 hour',
                            $8, $9, $10, $11, $12, $13, $14, $15
                        )
                    """, "resource-key-1", "resource-evidence-job", "provider-test",
                         "account-test-1", "runtime-123", "RUNNING",
                         datetime.now(timezone.utc) + timedelta(hours=1), False,
                         "request-future-timestamp", "3" * 64, "adapter-1", "policy-1",
                         "resource-supervisor", lease_hash, cleanup_revision)
                self.assertEqual(
                    getattr(future_observation.exception, "sqlstate", None), "22023"
                )

                observation_id = await connection.fetchval("""
                    SELECT public.sandbox_broker_record_provider_observation(
                        $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15
                    )
                """, "resource-key-1", "resource-evidence-job", "provider-test",
                     "account-test-1", "runtime-123", "ABSENT", NOW, False,
                     "request-123", "d" * 64, "adapter-1", "policy-1",
                     "resource-supervisor", lease_hash, cleanup_revision)
                duplicate_observation_id = await connection.fetchval("""
                    SELECT public.sandbox_broker_record_provider_observation(
                        $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15
                    )
                """, "resource-key-1", "resource-evidence-job", "provider-test",
                     "account-test-1", "runtime-123", "ABSENT", NOW, True,
                     "request-124", "e" * 64, "adapter-1", "policy-1",
                     "resource-supervisor", lease_hash, cleanup_revision)
                self.assertNotEqual(observation_id, duplicate_observation_id)

                # A stale token must not append an otherwise valid observation.
                with self.assertRaises(Exception) as wrong_observation_token:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_record_provider_observation(
                            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12,
                            $13, $14, $15
                        )
                    """, "resource-key-1", "resource-evidence-job", "provider-test",
                         "account-test-1", "runtime-123", "UNKNOWN", NOW, False,
                         "request-wrong-token", "1" * 64, "adapter-1", "policy-1",
                         "resource-supervisor", "c" * 64, cleanup_revision)
                self.assertEqual(
                    getattr(wrong_observation_token.exception, "sqlstate", None),
                    "22023",
                )

                with self.assertRaises(Exception) as mismatch:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_record_provider_observation(
                            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15
                        )
                    """, "resource-key-1", "resource-evidence-job", "provider-test",
                         "wrong-account", "runtime-123", "ABSENT", NOW, True,
                         "request-125", "f" * 64, "adapter-1", "policy-1",
                         "resource-supervisor", lease_hash, cleanup_revision)
                self.assertEqual(
                    getattr(mismatch.exception, "sqlstate", None), "22023"
                )

                # Hold the resource row while the termination request waits.
                # Its lease expires during the wait; the procedure must recheck
                # after acquiring the resource lock and refuse the stale request.
                await connection.execute("RESET SESSION AUTHORIZATION")
                await connection.execute(
                    "UPDATE public.sandbox_broker_resources "
                    "SET lifecycle_state = 'ACTIVE', revision = 2, "
                    "updated_at = clock_timestamp() WHERE resource_key = $1",
                    "resource-key-1",
                )
                await connection.execute(
                    "UPDATE public.sandbox_broker_jobs "
                    "SET cleanup_lease_expires_at = clock_timestamp() + interval '2 seconds' "
                    "WHERE job_id = $1",
                    "resource-evidence-job",
                )
                await connection.execute(
                    "SET SESSION AUTHORIZATION sandbox_test_resource_supervisor"
                )
                async with self.pool.acquire() as resource_blocker:
                    async with resource_blocker.transaction():
                        await resource_blocker.fetchrow(
                            "SELECT resource_key FROM public.sandbox_broker_resources "
                            "WHERE resource_key = $1 FOR UPDATE",
                            "resource-key-1",
                        )
                        pending_request = asyncio.create_task(connection.fetchval("""
                            SELECT public.sandbox_broker_request_resource_termination(
                                $1, $2, $3, $4, $5, $6
                            )
                        """, "resource-evidence-job", "resource-key-1", 2,
                             "resource-supervisor", lease_hash, cleanup_revision))
                        await asyncio.sleep(2.2)
                    delayed_termination_request = await pending_request
                self.assertIs(delayed_termination_request, False)

                # Expiry is checked with clock_timestamp(), not transaction time.
                # Change fixture state as the privileged test role, then restore
                # the restricted supervisor identity for the procedure call.
                await connection.execute("RESET SESSION AUTHORIZATION")
                await connection.execute(
                    "UPDATE public.sandbox_broker_jobs "
                    "SET cleanup_lease_expires_at = clock_timestamp() - interval '1 second' "
                    "WHERE job_id = $1",
                    "resource-evidence-job",
                )
                await connection.execute(
                    "SET SESSION AUTHORIZATION sandbox_test_resource_supervisor"
                )
                expired_termination_request = await connection.fetchval("""
                    SELECT public.sandbox_broker_request_resource_termination(
                        $1, $2, $3, $4, $5, $6
                    )
                """, "resource-evidence-job", "resource-key-1", 1,
                     "resource-supervisor", lease_hash, cleanup_revision)
                self.assertIs(expired_termination_request, False)

                with self.assertRaises(Exception) as expired_resource_read:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_get_cleanup_resource($1, $2, $3, $4)
                    """, "resource-evidence-job", "resource-supervisor",
                         lease_hash, cleanup_revision)
                self.assertEqual(
                    getattr(expired_resource_read.exception, "sqlstate", None),
                    "22023",
                )

                with self.assertRaises(Exception) as expired_observation_lease:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_record_provider_observation(
                            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12,
                            $13, $14, $15
                        )
                    """, "resource-key-1", "resource-evidence-job", "provider-test",
                         "account-test-1", "runtime-123", "UNKNOWN", NOW, False,
                         "request-expired-lease", "2" * 64, "adapter-1", "policy-1",
                         "resource-supervisor", lease_hash, cleanup_revision)
                self.assertEqual(
                    getattr(expired_observation_lease.exception, "sqlstate", None),
                    "22023",
                )
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")

            # API, worker, provisioner, and supervisor have no direct table
            # mutation rights; all writes pass through scoped procedures.
            for role in (
                "sandbox_broker_api",
                "sandbox_broker_worker",
                "sandbox_broker_provisioner",
                "sandbox_broker_supervisor",
            ):
                privileges = await connection.fetchrow("""
                    SELECT
                        has_table_privilege($1, 'public.sandbox_broker_resources', 'INSERT') AS resource_insert,
                        has_table_privilege($1, 'public.sandbox_broker_resources', 'UPDATE') AS resource_update,
                        has_table_privilege($1, 'public.sandbox_broker_provider_observations', 'INSERT') AS observation_insert,
                        has_table_privilege($1, 'public.sandbox_broker_provider_observations', 'UPDATE') AS observation_update,
                        has_table_privilege($1, 'public.sandbox_broker_provider_observations', 'DELETE') AS observation_delete
                """, role)
                self.assertFalse(any(privileges.values()), role)

            stored = await connection.fetch("""
                SELECT status, authoritative, response_digest
                FROM public.sandbox_broker_provider_observations
                WHERE resource_key = $1
                ORDER BY observation_id
            """, "resource-key-1")
            self.assertEqual(len(stored), 2)
            self.assertEqual(
                [(row["status"], row["authoritative"], row["response_digest"].strip())
                 for row in stored],
                [("ABSENT", False, "d" * 64), ("ABSENT", True, "e" * 64)],
            )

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

    async def test_global_admission_never_exceeds_limit_across_tenants(self):
        limited = PostgresBrokerStore(
            self.pool, clock=lambda: NOW,
            max_active_jobs_per_tenant=10, max_active_jobs_global=2,
        )
        requests = [
            validated_request(
                job_id=f"global-job-{index}",
                idempotency_key=f"global-idem-{index}",
                request_nonce=f"global-nonce-{index}",
                tenant_id=f"global-tenant-{index}",
            )
            for index in range(8)
        ]
        results = await asyncio.gather(*[
            limited.accept_request(request) for request in requests
        ], return_exceptions=True)
        self.assertEqual(sum(isinstance(item, tuple) for item in results), 2)
        self.assertEqual(sum(isinstance(item, BrokerQuotaExceeded) for item in results), 6)
        async with self.pool.acquire() as connection:
            count = await connection.fetchval(
                "SELECT count(*) FROM sandbox_broker_jobs WHERE state = ANY($1::text[])",
                ["QUEUED", "VALIDATING", "STARTING", "RUNNING", "COLLECTING"],
            )
        self.assertEqual(count, 2)

    async def test_global_quota_allows_idempotent_retry_when_full(self):
        limited = PostgresBrokerStore(
            self.pool, clock=lambda: NOW,
            max_active_jobs_per_tenant=10, max_active_jobs_global=1,
        )
        request = validated_request()
        original, created = await limited.accept_request(request)
        self.assertTrue(created)
        replay, replay_created = await limited.accept_request(request)
        self.assertFalse(replay_created)
        self.assertEqual(replay, original)
        with self.assertRaises(BrokerQuotaExceeded):
            await limited.accept_request(validated_request(
                job_id="global-full-job", idempotency_key="global-full-idem",
                request_nonce="global-full-nonce", tenant_id="another-tenant",
            ))

    async def test_concurrent_revision_transition_has_one_winner(self):
        await self.store.accept_request(validated_request())
        claim = await self.store.claim_next(
            worker_id="worker-concurrent-transition", lease_seconds=60,
        )
        results = await asyncio.gather(*[
            self.store.transition_with_lease(
                tenant_id="integration-tenant",
                job_id="integration-job-1",
                worker_id="worker-concurrent-transition",
                lease_token=claim["lease_token"],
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

    async def test_worker_claim_heartbeat_and_lease_bound_transition(self):
        await self.store.accept_request(validated_request())
        claim = await self.store.claim_next(worker_id="worker-a", lease_seconds=60)
        self.assertIsNotNone(claim)
        self.assertEqual(claim["record"]["state"], "QUEUED")
        self.assertIsNone(await self.store.claim_next(worker_id="worker-b"))
        heartbeat = await self.store.heartbeat(
            job_id="integration-job-1",
            worker_id="worker-a",
            lease_token=claim["lease_token"],
            lease_seconds=60,
        )
        self.assertFalse(heartbeat["cancel_requested"])
        updated = await self.store.transition_with_lease(
            tenant_id="integration-tenant",
            job_id="integration-job-1",
            worker_id="worker-a",
            lease_token=claim["lease_token"],
            next_state="VALIDATING",
            expected_revision=0,
        )
        self.assertEqual((updated["state"], updated["revision"]), ("VALIDATING", 1))
        async with self.pool.acquire() as connection:
            row = await connection.fetchrow(
                "SELECT lease_owner, lease_token_hash, lease_expires_at, attempt_count FROM sandbox_broker_jobs WHERE job_id = $1",
                "integration-job-1",
            )
        self.assertEqual(row["lease_owner"], "worker-a")
        self.assertNotEqual(row["lease_token_hash"], claim["lease_token"])
        self.assertEqual(row["attempt_count"], 1)

    async def test_heartbeat_cannot_extend_past_fixed_attempt_deadline(self):
        bounded = PostgresBrokerStore(
            self.pool, clock=lambda: NOW, max_job_runtime_seconds=60
        )
        await bounded.accept_request(validated_request())
        claim = await bounded.claim_next(worker_id="bounded-worker", lease_seconds=10)
        heartbeat = await bounded.heartbeat(
            job_id="integration-job-1", worker_id="bounded-worker",
            lease_token=claim["lease_token"], lease_seconds=900,
        )
        self.assertEqual(heartbeat["lease_expires_at"], heartbeat["lease_deadline_at"])
        async with self.pool.acquire() as connection:
            row = await connection.fetchrow(
                "SELECT lease_expires_at, lease_deadline_at FROM sandbox_broker_jobs WHERE job_id = $1",
                "integration-job-1",
            )
        self.assertEqual(row["lease_expires_at"], row["lease_deadline_at"])

    async def test_claims_rotate_to_tenant_waiting_longest(self):
        for index in range(3):
            await self.store.accept_request(validated_request(
                job_id=f"fair-a-{index}", tenant_id="tenant-a",
                idempotency_key=f"fair-a-idem-{index}",
                request_nonce=f"fair-a-nonce-{index}",
            ))
        await self.store.accept_request(validated_request(
            job_id="fair-b-0", tenant_id="tenant-b",
            idempotency_key="fair-b-idem-0", request_nonce="fair-b-nonce-0",
        ))

        first = await self.store.claim_next(worker_id="fair-worker-1")
        second = await self.store.claim_next(worker_id="fair-worker-2")
        self.assertEqual(first["record"]["tenant_id"], "tenant-a")
        self.assertEqual(second["record"]["tenant_id"], "tenant-b")

    async def test_concurrent_workers_claim_distinct_jobs(self):
        await self.store.accept_request(validated_request())
        await self.store.accept_request(validated_request(
            job_id="integration-job-2",
            idempotency_key="integration-idem-2",
            request_nonce="integration-nonce-2",
        ))
        first, second = await asyncio.gather(
            self.store.claim_next(worker_id="worker-one"),
            self.store.claim_next(worker_id="worker-two"),
        )
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertNotEqual(first["record"]["job_id"], second["record"]["job_id"])
        self.assertEqual(
            {first["record"]["job_id"], second["record"]["job_id"]},
            {"integration-job-1", "integration-job-2"},
        )

    async def test_expired_worker_lease_can_be_reclaimed_and_old_worker_fenced(self):
        await self.store.accept_request(validated_request())
        first = await self.store.claim_next(worker_id="worker-old", lease_seconds=60)
        async with self.pool.acquire() as connection:
            await connection.execute(
                "UPDATE sandbox_broker_jobs SET lease_expires_at = now() - interval '1 second' WHERE job_id = $1",
                "integration-job-1",
            )
        second = await self.store.claim_next(worker_id="worker-new", lease_seconds=60)
        self.assertIsNotNone(second)
        self.assertEqual(second["record"]["state"], "QUEUED")
        with self.assertRaises(BrokerLeaseLost):
            await self.store.heartbeat(
                job_id="integration-job-1",
                worker_id="worker-old",
                lease_token=first["lease_token"],
            )
        with self.assertRaises(BrokerLeaseLost):
            await self.store.transition_with_lease(
                tenant_id="integration-tenant",
                job_id="integration-job-1",
                worker_id="worker-old",
                lease_token=first["lease_token"],
                next_state="VALIDATING",
                expected_revision=0,
            )
        updated = await self.store.transition_with_lease(
            tenant_id="integration-tenant",
            job_id="integration-job-1",
            worker_id="worker-new",
            lease_token=second["lease_token"],
            next_state="VALIDATING",
            expected_revision=0,
        )
        self.assertEqual(updated["state"], "VALIDATING")
        async with self.pool.acquire() as connection:
            attempts = await connection.fetchval(
                "SELECT attempt_count FROM sandbox_broker_jobs WHERE job_id = $1",
                "integration-job-1",
            )
        self.assertEqual(attempts, 2)

    async def test_exhausted_job_is_quarantined_and_does_not_starve_next_job(self):
        limited = PostgresBrokerStore(
            self.pool, clock=lambda: NOW, max_worker_attempts=1
        )
        await limited.accept_request(validated_request())
        await limited.accept_request(validated_request(
            job_id="integration-job-2",
            idempotency_key="integration-idem-2",
            request_nonce="integration-nonce-2",
        ))
        first = await limited.claim_next(worker_id="worker-first", lease_seconds=60)
        self.assertEqual(first["record"]["job_id"], "integration-job-1")
        async with self.pool.acquire() as connection:
            await connection.execute(
                "UPDATE sandbox_broker_jobs SET lease_expires_at = now() - interval '1 second' WHERE job_id = $1",
                "integration-job-1",
            )
        with self.assertRaises(BrokerLeaseLost):
            await limited.heartbeat(
                job_id="integration-job-1", worker_id="worker-first",
                lease_token=first["lease_token"], lease_seconds=60,
            )
        with self.assertRaises(BrokerLeaseLost):
            await limited.transition_with_lease(
                tenant_id="integration-tenant", job_id="integration-job-1",
                worker_id="worker-first", lease_token=first["lease_token"],
                next_state="VALIDATING", expected_revision=0,
            )
        second = await limited.claim_next(worker_id="worker-second", lease_seconds=60)
        self.assertEqual(second["record"]["job_id"], "integration-job-2")
        failed = await limited.get_job(
            tenant_id="integration-tenant", job_id="integration-job-1"
        )
        self.assertEqual((failed["state"], failed["revision"]), ("QUEUED", 0))
        async with self.pool.acquire() as connection:
            row = await connection.fetchrow(
                "SELECT lease_owner, lease_token_hash, lease_expires_at, attempt_count FROM sandbox_broker_jobs WHERE job_id = $1",
                "integration-job-1",
            )
        self.assertEqual(row["lease_owner"], "worker-first")
        self.assertIsNotNone(row["lease_token_hash"])
        self.assertLessEqual(row["lease_expires_at"], datetime.now(timezone.utc))
        self.assertEqual(row["attempt_count"], 1)
        # Exhausted work remains active for explicit cleanup/reconciliation;
        # it is not falsely marked terminal while an orphan worker may exist.
        self.assertIsNone(await limited.claim_next(worker_id="worker-third"))
        exhausted = await limited.list_exhausted_jobs(tenant_id="integration-tenant")
        self.assertEqual(len(exhausted), 1)
        self.assertEqual(exhausted[0]["record"]["job_id"], "integration-job-1")
        self.assertEqual(exhausted[0]["attempt_count"], 1)
        self.assertNotIn("lease_token", exhausted[0])

    async def test_unclaimed_queued_job_cancels_immediately_and_releases_quota(self):
        limited = PostgresBrokerStore(
            self.pool, clock=lambda: NOW, max_active_jobs_per_tenant=1
        )
        await limited.accept_request(validated_request())
        self.assertTrue(await limited.request_cancel(
            tenant_id="integration-tenant", job_id="integration-job-1"
        ))
        cancelled = await limited.get_job(
            tenant_id="integration-tenant", job_id="integration-job-1"
        )
        self.assertEqual((cancelled["state"], cancelled["revision"]), ("CANCELLED", 1))
        self.assertIsNone(await limited.claim_next(worker_id="worker-after-cancel"))
        self.assertFalse(await limited.request_cancel(
            tenant_id="integration-tenant", job_id="integration-job-1"
        ))
        next_record, created = await limited.accept_request(validated_request(
            job_id="integration-job-2",
            idempotency_key="integration-idem-2",
            request_nonce="integration-nonce-2",
        ))
        self.assertTrue(created)
        self.assertEqual(next_record["state"], "QUEUED")

    async def test_cancel_racing_with_claim_never_loses_cancellation(self):
        await self.store.accept_request(validated_request())
        claim_result, cancel_result = await asyncio.gather(
            self.store.claim_next(worker_id="worker-race", lease_seconds=60),
            self.store.request_cancel(
                tenant_id="integration-tenant", job_id="integration-job-1"
            ),
        )
        self.assertTrue(cancel_result)
        if claim_result is None:
            stored = await self.store.get_job(
                tenant_id="integration-tenant", job_id="integration-job-1"
            )
            self.assertEqual(stored["state"], "CANCELLED")
        else:
            heartbeat = await self.store.heartbeat(
                job_id="integration-job-1",
                worker_id="worker-race",
                lease_token=claim_result["lease_token"],
            )
            self.assertTrue(heartbeat["cancel_requested"])
            cancelled = await self.store.transition_with_lease(
                tenant_id="integration-tenant",
                job_id="integration-job-1",
                worker_id="worker-race",
                lease_token=claim_result["lease_token"],
                next_state="CLEANUP_PENDING",
                expected_revision=0,
                outcome_candidate="CANCELLED",
            )
            self.assertEqual(cancelled["state"], "CLEANUP_PENDING")
        stored = await self.store.get_job(
            tenant_id="integration-tenant", job_id="integration-job-1"
        )
        self.assertEqual(
            stored["state"], "CANCELLED" if claim_result is None else "CLEANUP_PENDING"
        )

    async def test_overdue_cancellation_is_reported_without_mutating_job(self):
        await self.store.accept_request(validated_request())
        claim = await self.store.claim_next(worker_id="worker-overdue", lease_seconds=60)
        await self.store.transition_with_lease(
            tenant_id="integration-tenant", job_id="integration-job-1",
            worker_id="worker-overdue", lease_token=claim["lease_token"],
            next_state="VALIDATING", expected_revision=0,
        )
        self.assertTrue(await self.store.request_cancel(
            tenant_id="integration-tenant", job_id="integration-job-1"
        ))
        heartbeat = await self.store.heartbeat(
            job_id="integration-job-1", worker_id="worker-overdue",
            lease_token=claim["lease_token"],
        )
        self.assertTrue(heartbeat["cancel_requested"])
        self.assertIsNotNone(heartbeat["cancellation_deadline_at"])
        original_deadline = heartbeat["cancellation_deadline_at"]
        self.assertTrue(await self.store.request_cancel(
            tenant_id="integration-tenant", job_id="integration-job-1"
        ))
        repeated = await self.store.heartbeat(
            job_id="integration-job-1", worker_id="worker-overdue",
            lease_token=claim["lease_token"],
        )
        self.assertEqual(repeated["cancellation_deadline_at"], original_deadline)
        async with self.pool.acquire() as connection:
            await connection.execute(
                """
                UPDATE sandbox_broker_jobs
                SET cancel_requested_at = now() - interval '121 seconds',
                    cancellation_deadline_at = now() - interval '1 second'
                WHERE job_id = $1
                """,
                "integration-job-1",
            )
        overdue = await self.store.list_cancellation_overdue_jobs(
            tenant_id="integration-tenant"
        )
        self.assertEqual(len(overdue), 1)
        self.assertEqual(overdue[0]["record"]["state"], "VALIDATING")
        self.assertEqual(overdue[0]["lease_owner"], "worker-overdue")
        self.assertEqual(await self.store.list_cancellation_overdue_jobs(
            tenant_id="another-tenant"
        ), [])
        stored = await self.store.get_job(
            tenant_id="integration-tenant", job_id="integration-job-1"
        )
        self.assertEqual(stored["state"], "VALIDATING")
        async with self.pool.acquire() as connection:
            row = await connection.fetchrow(
                "SELECT lease_owner, cancel_requested FROM sandbox_broker_jobs WHERE job_id = $1",
                "integration-job-1",
            )
        self.assertEqual(row["lease_owner"], "worker-overdue")
        self.assertTrue(row["cancel_requested"])

    async def test_worker_can_only_submit_failure_to_cleanup_pending(self):
        limited = PostgresBrokerStore(
            self.pool, clock=lambda: NOW, max_active_jobs_per_tenant=1,
            max_active_jobs_global=1,
        )
        await limited.accept_request(validated_request())
        claim = await limited.claim_next(worker_id="worker-fail", lease_seconds=60)
        revision = 0
        for state in ("VALIDATING", "STARTING", "RUNNING", "COLLECTING"):
            updated = await limited.transition_with_lease(
                tenant_id="integration-tenant", job_id="integration-job-1",
                worker_id="worker-fail", lease_token=claim["lease_token"],
                next_state=state, expected_revision=revision,
            )
            revision = updated["revision"]

        with self.assertRaises(BrokerPersistenceError):
            await limited.transition_with_lease(
                tenant_id="integration-tenant", job_id="integration-job-1",
                worker_id="worker-fail", lease_token=claim["lease_token"],
                next_state="FAIL", expected_revision=revision,
                vm_cleanup_confirmed=True,
            )
        with self.assertRaises(BrokerPersistenceError):
            await limited.transition_with_lease(
                tenant_id="integration-tenant", job_id="integration-job-1",
                worker_id="worker-fail", lease_token=claim["lease_token"],
                next_state="CLEANUP_PENDING", expected_revision=revision,
                outcome_candidate="PASS", verified_report=True,
            )

        pending = await limited.transition_with_lease(
            tenant_id="integration-tenant", job_id="integration-job-1",
            worker_id="worker-fail", lease_token=claim["lease_token"],
            next_state="CLEANUP_PENDING", expected_revision=revision,
            outcome_candidate="FAIL",
        )
        self.assertEqual(pending["state"], "CLEANUP_PENDING")
        async with self.pool.acquire() as connection:
            row = await connection.fetchrow(
                "SELECT state, outcome_candidate, lease_owner FROM sandbox_broker_jobs WHERE job_id = $1",
                "integration-job-1",
            )
        self.assertEqual(row["state"], "CLEANUP_PENDING")
        self.assertEqual(row["outcome_candidate"], "FAIL")
        self.assertIsNone(row["lease_owner"])

        # Pending cleanup still occupies tenant quota and cannot be claimed as
        # ordinary execution work.
        with self.assertRaises(BrokerQuotaExceeded):
            await limited.accept_request(validated_request(
                job_id="integration-job-2",
                idempotency_key="integration-idem-2",
                request_nonce="integration-nonce-2",
            ))
        with self.assertRaises(BrokerQuotaExceeded):
            await limited.accept_request(validated_request(
                job_id="integration-job-global",
                tenant_id="other-integration-tenant",
                idempotency_key="integration-idem-global",
                request_nonce="integration-nonce-global",
            ))
        self.assertIsNone(await limited.claim_next(worker_id="worker-next"))
        listed = await limited.list_cleanup_pending_jobs(
            tenant_id="integration-tenant"
        )
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["outcome_candidate"], "FAIL")

    async def test_generic_transition_cannot_mutate_any_claimed_job(self):
        await self.store.accept_request(validated_request())
        with self.assertRaises(BrokerLeaseLost):
            await self.store.transition(
                tenant_id="integration-tenant", job_id="integration-job-1",
                next_state="VALIDATING", expected_revision=0,
            )
        claim = await self.store.claim_next(worker_id="worker-generic-cancel", lease_seconds=60)
        with self.assertRaises(BrokerLeaseLost):
            await self.store.transition(
                tenant_id="integration-tenant", job_id="integration-job-1",
                next_state="VALIDATING", expected_revision=0,
            )
        with self.assertRaises(BrokerLeaseLost):
            await self.store.transition(
                tenant_id="integration-tenant", job_id="integration-job-1",
                next_state="CANCELLED", expected_revision=0,
                vm_cleanup_confirmed=True,
            )
        async with self.pool.acquire() as connection:
            row = await connection.fetchrow(
                "SELECT state, revision, lease_owner, lease_token_hash, "
                "lease_expires_at, lease_deadline_at "
                "FROM sandbox_broker_jobs WHERE job_id = $1",
                "integration-job-1",
            )
        self.assertEqual((row["state"], row["revision"]), ("QUEUED", 0))
        self.assertEqual(row["lease_owner"], "worker-generic-cancel")
        self.assertIsNotNone(row["lease_token_hash"])
        self.assertIsNotNone(row["lease_expires_at"])
        self.assertIsNotNone(row["lease_deadline_at"])

        self.assertTrue(await self.store.request_cancel(
            tenant_id="integration-tenant", job_id="integration-job-1"
        ))
        with self.assertRaises(BrokerPersistenceError):
            await self.store.transition_with_lease(
                tenant_id="integration-tenant", job_id="integration-job-1",
                worker_id="worker-generic-cancel", lease_token=claim["lease_token"],
                next_state="CANCELLED", expected_revision=0,
                vm_cleanup_confirmed=True,
            )
        pending = await self.store.transition_with_lease(
            tenant_id="integration-tenant", job_id="integration-job-1",
            worker_id="worker-generic-cancel", lease_token=claim["lease_token"],
            next_state="CLEANUP_PENDING", expected_revision=0,
            outcome_candidate="CANCELLED",
        )
        self.assertEqual(pending["state"], "CLEANUP_PENDING")
        async with self.pool.acquire() as connection:
            row = await connection.fetchrow(
                "SELECT lease_owner, lease_token_hash, lease_expires_at, lease_deadline_at, outcome_candidate "
                "FROM sandbox_broker_jobs WHERE job_id = $1",
                "integration-job-1",
            )
        self.assertEqual(row["outcome_candidate"], "CANCELLED")
        self.assertIsNone(row["lease_owner"])
        self.assertIsNone(row["lease_token_hash"])
        self.assertIsNone(row["lease_expires_at"])
        self.assertIsNone(row["lease_deadline_at"])

    async def test_cancellation_is_durable_and_worker_must_acknowledge(self):
        await self.store.accept_request(validated_request())
        claim = await self.store.claim_next(worker_id="worker-cancel", lease_seconds=60)
        validating = await self.store.transition_with_lease(
            tenant_id="integration-tenant", job_id="integration-job-1",
            worker_id="worker-cancel", lease_token=claim["lease_token"],
            next_state="VALIDATING", expected_revision=0,
        )
        self.assertTrue(await self.store.request_cancel(
            tenant_id="integration-tenant", job_id="integration-job-1"
        ))
        heartbeat = await self.store.heartbeat(
            job_id="integration-job-1",
            worker_id="worker-cancel",
            lease_token=claim["lease_token"],
        )
        self.assertTrue(heartbeat["cancel_requested"])
        with self.assertRaises(BrokerCancellationRequested):
            await self.store.transition_with_lease(
                tenant_id="integration-tenant",
                job_id="integration-job-1",
                worker_id="worker-cancel",
                lease_token=claim["lease_token"],
                next_state="STARTING",
                expected_revision=validating["revision"],
            )
        with self.assertRaises(BrokerPersistenceError):
            await self.store.transition_with_lease(
                tenant_id="integration-tenant",
                job_id="integration-job-1",
                worker_id="worker-cancel",
                lease_token=claim["lease_token"],
                next_state="CANCELLED",
                expected_revision=validating["revision"],
                vm_cleanup_confirmed=True,
            )
        pending = await self.store.transition_with_lease(
            tenant_id="integration-tenant",
            job_id="integration-job-1",
            worker_id="worker-cancel",
            lease_token=claim["lease_token"],
            next_state="CLEANUP_PENDING",
            expected_revision=validating["revision"],
            outcome_candidate="CANCELLED",
        )
        self.assertEqual(pending["state"], "CLEANUP_PENDING")
        async with self.pool.acquire() as connection:
            row = await connection.fetchrow(
                "SELECT lease_owner, cancel_requested, outcome_candidate FROM sandbox_broker_jobs WHERE job_id = $1",
                "integration-job-1",
            )
        self.assertIsNone(row["lease_owner"])
        self.assertTrue(row["cancel_requested"])
        self.assertEqual(row["outcome_candidate"], "CANCELLED")

    async def test_database_rejects_worker_role_terminalization(self):
        await self.store.accept_request(validated_request())
        import asyncpg

        async with self.pool.acquire() as connection:
            async with connection.transaction():
                await connection.execute("SET LOCAL ROLE sandbox_broker_worker")
                with self.assertRaises(asyncpg.PostgresError):
                    async with connection.transaction():
                        await connection.execute(
                            """
                            UPDATE sandbox_broker_jobs
                            SET state = 'FAIL', revision = 1,
                                record = jsonb_set(
                                    jsonb_set(record, '{state}', '"FAIL"'),
                                    '{revision}', '1'
                                )
                            WHERE job_id = $1
                            """,
                            "integration-job-1",
                        )
        stored = await self.store.get_job(
            tenant_id="integration-tenant", job_id="integration-job-1"
        )
        self.assertEqual((stored["state"], stored["revision"]), ("QUEUED", 0))

        await self.store.transition(
            tenant_id="integration-tenant", job_id="integration-job-1",
            next_state="CANCELLED", expected_revision=0,
        )
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                await connection.execute("SET LOCAL ROLE sandbox_broker_worker")
                with self.assertRaises(asyncpg.PostgresError):
                    async with connection.transaction():
                        await connection.execute(
                            """
                            UPDATE sandbox_broker_jobs
                            SET state = 'QUEUED', revision = 2,
                                record = jsonb_set(
                                    jsonb_set(record, '{state}', '"QUEUED"'),
                                    '{revision}', '2'
                                )
                            WHERE job_id = $1
                            """,
                            "integration-job-1",
                        )
        stored = await self.store.get_job(
            tenant_id="integration-tenant", job_id="integration-job-1"
        )
        self.assertEqual((stored["state"], stored["revision"]), ("CANCELLED", 1))

    async def test_database_rejects_worker_finalizing_cleanup_pending(self):
        await self.store.accept_request(validated_request())
        claim = await self.store.claim_next(worker_id="worker-db-guard", lease_seconds=60)
        validating = await self.store.transition_with_lease(
            tenant_id="integration-tenant", job_id="integration-job-1",
            worker_id="worker-db-guard", lease_token=claim["lease_token"],
            next_state="VALIDATING", expected_revision=0,
        )
        await self.store.transition_with_lease(
            tenant_id="integration-tenant", job_id="integration-job-1",
            worker_id="worker-db-guard", lease_token=claim["lease_token"],
            next_state="CLEANUP_PENDING", expected_revision=validating["revision"],
            outcome_candidate="FAIL",
        )
        import asyncpg

        async with self.pool.acquire() as connection:
            async with connection.transaction():
                await connection.execute("SET LOCAL ROLE sandbox_broker_worker")
                with self.assertRaises(asyncpg.PostgresError):
                    async with connection.transaction():
                        await connection.execute(
                            """
                            UPDATE sandbox_broker_jobs
                            SET state = 'FAIL', revision = 2,
                                outcome_candidate = NULL,
                                record = jsonb_set(
                                    jsonb_set(record, '{state}', '"FAIL"'),
                                    '{revision}', '2'
                                )
                            WHERE job_id = $1
                            """,
                            "integration-job-1",
                        )
        stored = await self.store.get_job(
            tenant_id="integration-tenant", job_id="integration-job-1"
        )
        self.assertEqual((stored["state"], stored["revision"]), ("CLEANUP_PENDING", 2))
        async with self.pool.acquire() as connection:
            row = await connection.fetchrow(
                "SELECT outcome_candidate, lease_owner FROM sandbox_broker_jobs WHERE job_id = $1",
                "integration-job-1",
            )
        self.assertEqual(row["outcome_candidate"], "FAIL")
        self.assertIsNone(row["lease_owner"])

    async def test_tenant_scoping_and_database_record_constraint(self):
        await self.store.accept_request(validated_request())
        with self.assertRaises(BrokerJobNotFound):
            await self.store.get_job(
                tenant_id="different-tenant", job_id="integration-job-1"
            )
        import asyncpg

        async with self.pool.acquire() as connection:
            with self.assertRaises(asyncpg.PostgresError) as rejected:
                await connection.execute(
                    """
                    UPDATE sandbox_broker_jobs
                    SET record = jsonb_set(record, '{tenant_id}', '"forged"')
                    WHERE job_id = $1
                    """,
                    "integration-job-1",
                )
            self.assertIn(rejected.exception.sqlstate, {"23514", "P0001"})


    async def test_database_rejects_illegal_worker_state_jump(self):
        await self.store.accept_request(validated_request())
        import asyncpg

        async with self.pool.acquire() as connection:
            async with connection.transaction():
                await connection.execute("SET LOCAL ROLE sandbox_broker_worker")
                with self.assertRaises(asyncpg.PostgresError):
                    async with connection.transaction():
                        await connection.execute(
                            """
                            UPDATE sandbox_broker_jobs
                            SET state = 'RUNNING', revision = 1,
                                record = jsonb_set(
                                    jsonb_set(record, '{state}', '"RUNNING"'),
                                    '{revision}', '1'
                                )
                            WHERE job_id = $1
                            """,
                            "integration-job-1",
                        )
        stored = await self.store.get_job(
            tenant_id="integration-tenant", job_id="integration-job-1"
        )
        self.assertEqual((stored["state"], stored["revision"]), ("QUEUED", 0))

    async def test_database_rejects_worker_state_change_without_claimed_lease(self):
        await self.store.accept_request(validated_request())
        import asyncpg

        async with self.pool.acquire() as connection:
            async with connection.transaction():
                await connection.execute("SET LOCAL ROLE sandbox_broker_worker")
                with self.assertRaises(asyncpg.PostgresError):
                    async with connection.transaction():
                        await connection.execute(
                            """
                            UPDATE sandbox_broker_jobs
                            SET state = 'VALIDATING', revision = 1,
                                record = jsonb_set(
                                    jsonb_set(record, '{state}', '"VALIDATING"'),
                                    '{revision}', '1'
                                )
                            WHERE job_id = $1
                            """,
                            "integration-job-1",
                        )
        stored = await self.store.get_job(
            tenant_id="integration-tenant", job_id="integration-job-1"
        )
        self.assertEqual((stored["state"], stored["revision"]), ("QUEUED", 0))


    async def test_database_rejects_worker_mutating_tenant_identity(self):
        await self.store.accept_request(validated_request())
        import asyncpg

        async with self.pool.acquire() as connection:
            async with connection.transaction():
                await connection.execute("SET LOCAL ROLE sandbox_broker_worker")
                with self.assertRaises(asyncpg.PostgresError):
                    async with connection.transaction():
                        await connection.execute(
                            """
                            UPDATE sandbox_broker_jobs
                            SET tenant_id = 'attacker-tenant',
                                record = jsonb_set(record, '{tenant_id}', '"attacker-tenant"')
                            WHERE job_id = $1
                            """,
                            "integration-job-1",
                        )
        stored = await self.store.get_job(
            tenant_id="integration-tenant", job_id="integration-job-1"
        )
        self.assertEqual(stored["tenant_id"], "integration-tenant")


    async def test_service_roles_have_no_direct_broker_table_privileges(self):
        async with self.pool.acquire() as connection:
            for role in ("sandbox_broker_worker", "sandbox_broker_supervisor"):
                async with connection.transaction():
                    await connection.execute(f"SET LOCAL ROLE {role}")
                    privileges = await connection.fetchrow(
                        """
                        SELECT
                            has_table_privilege(current_user, 'sandbox_broker_jobs', 'SELECT') AS can_select,
                            has_table_privilege(current_user, 'sandbox_broker_jobs', 'INSERT') AS can_insert,
                            has_table_privilege(current_user, 'sandbox_broker_jobs', 'UPDATE') AS can_update,
                            has_table_privilege(current_user, 'sandbox_broker_jobs', 'DELETE') AS can_delete,
                            has_table_privilege(current_user, 'sandbox_broker_tenant_scheduler', 'SELECT') AS can_read_scheduler
                        """
                    )
                    self.assertEqual(
                        dict(privileges),
                        {
                            "can_select": False,
                            "can_insert": False,
                            "can_update": False,
                            "can_delete": False,
                            "can_read_scheduler": False,
                        },
                        msg=f"{role} must not have direct table access",
                    )


    async def test_database_principal_binds_tenant_scoped_read_api(self):
        await self.store.accept_request(validated_request(
            job_id="tenant-a-private-job", tenant_id="tenant-a",
            idempotency_key="tenant-a-idem", request_nonce="tenant-a-nonce",
        ))
        await self.store.accept_request(validated_request(
            job_id="tenant-b-private-job", tenant_id="tenant-b",
            idempotency_key="tenant-b-idem", request_nonce="tenant-b-nonce",
        ))
        async with self.pool.acquire() as connection:
            await connection.execute("""
                DO $roles$
                BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sandbox_test_tenant_a') THEN
                        CREATE ROLE sandbox_test_tenant_a LOGIN;
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sandbox_test_tenant_b') THEN
                        CREATE ROLE sandbox_test_tenant_b LOGIN;
                    END IF;
                END;
                $roles$;
                GRANT sandbox_broker_worker TO sandbox_test_tenant_a, sandbox_test_tenant_b;
            """)
            await connection.execute("""
                INSERT INTO sandbox_broker_tenant_principals(database_role, tenant_id)
                VALUES ('sandbox_test_tenant_a', 'tenant-a'),
                       ('sandbox_test_tenant_b', 'tenant-b')
                ON CONFLICT (database_role) DO UPDATE SET tenant_id = EXCLUDED.tenant_id
            """)
            original_session_user = await connection.fetchval("SELECT session_user")
            try:
                await connection.execute("SET SESSION AUTHORIZATION sandbox_test_tenant_a")
                own = await connection.fetchval(
                    "SELECT public.sandbox_broker_get_own_job($1)",
                    "tenant-a-private-job",
                )
                other = await connection.fetchval(
                    "SELECT public.sandbox_broker_get_own_job($1)",
                    "tenant-b-private-job",
                )
                await connection.execute("SET app.tenant_id = 'tenant-b'")
                after_forged_guc = await connection.fetchval(
                    "SELECT public.sandbox_broker_get_own_job($1)",
                    "tenant-a-private-job",
                )
                can_read_table = await connection.fetchval(
                    "SELECT has_table_privilege(session_user, 'public.sandbox_broker_jobs', 'SELECT')"
                )
                can_read_principal_map = await connection.fetchval(
                    "SELECT has_table_privilege(session_user, 'public.sandbox_broker_tenant_principals', 'SELECT')"
                )
                function_owner = await connection.fetchval("""
                    SELECT pg_get_userbyid(proowner)
                    FROM pg_proc
                    WHERE oid = 'public.sandbox_broker_get_own_job(text)'::regprocedure
                """)
                secured_functions = await connection.fetch("""
                    SELECT proname, pg_get_userbyid(proowner) AS owner,
                           prosecdef, provolatile::TEXT AS provolatile, proconfig
                    FROM pg_proc
                    WHERE oid IN (
                        'public.sandbox_broker_get_own_job(text)'::regprocedure,
                        'public.sandbox_broker_accept_own_job(jsonb)'::regprocedure,
                        'public.sandbox_broker_claim_next(text,text,integer)'::regprocedure,
                        'public.sandbox_broker_heartbeat(text,text,text,integer)'::regprocedure,
                        'public.sandbox_broker_worker_transition(text,text,text,bigint,text,text)'::regprocedure,
                        'public.sandbox_broker_cancel_own_job(text)'::regprocedure,
                        'public.sandbox_broker_list_cleanup_pending(integer,timestamptz,text)'::regprocedure
                    )
                    ORDER BY proname
                """)
                worker_can_admit = await connection.fetchval("""
                    SELECT has_function_privilege(
                        'sandbox_broker_worker',
                        'public.sandbox_broker_accept_own_job(jsonb)',
                        'EXECUTE'
                    )
                """)
                worker_can_read_own_job = await connection.fetchval("""
                    SELECT has_function_privilege(
                        'sandbox_broker_worker',
                        'public.sandbox_broker_get_own_job(text)',
                        'EXECUTE'
                    )
                """)
                api_can_read_own_job = await connection.fetchval("""
                    SELECT has_function_privilege(
                        'sandbox_broker_api',
                        'public.sandbox_broker_get_own_job(text)',
                        'EXECUTE'
                    )
                """)
                supervisor_can_read_own_job = await connection.fetchval("""
                    SELECT has_function_privilege(
                        'sandbox_broker_supervisor',
                        'public.sandbox_broker_get_own_job(text)',
                        'EXECUTE'
                    )
                """)
                supervisor_can_list_cleanup = await connection.fetchval("""
                    SELECT has_function_privilege(
                        'sandbox_broker_supervisor',
                        'public.sandbox_broker_list_cleanup_pending(integer,timestamptz,text)',
                        'EXECUTE'
                    )
                """)
                worker_can_list_cleanup = await connection.fetchval("""
                    SELECT has_function_privilege(
                        'sandbox_broker_worker',
                        'public.sandbox_broker_list_cleanup_pending(integer,timestamptz,text)',
                        'EXECUTE'
                    )
                """)
                api_can_list_cleanup = await connection.fetchval("""
                    SELECT has_function_privilege(
                        'sandbox_broker_api',
                        'public.sandbox_broker_list_cleanup_pending(integer,timestamptz,text)',
                        'EXECUTE'
                    )
                """)
                supervisor_can_admit = await connection.fetchval("""
                    SELECT has_function_privilege(
                        'sandbox_broker_supervisor',
                        'public.sandbox_broker_accept_own_job(jsonb)',
                        'EXECUTE'
                    )
                """)
                supervisor_can_transition = await connection.fetchval("""
                    SELECT has_function_privilege(
                        'sandbox_broker_supervisor',
                        'public.sandbox_broker_worker_transition(text,text,text,bigint,text,text)',
                        'EXECUTE'
                    )
                """)
                supervisor_can_cancel = await connection.fetchval("""
                    SELECT has_function_privilege(
                        'sandbox_broker_supervisor',
                        'public.sandbox_broker_cancel_own_job(text)',
                        'EXECUTE'
                    )
                """)
                api_can_admit = await connection.fetchval("""
                    SELECT has_function_privilege(
                        'sandbox_broker_api',
                        'public.sandbox_broker_accept_own_job(jsonb)',
                        'EXECUTE'
                    )
                """)
                worker_can_claim = await connection.fetchval("""
                    SELECT has_function_privilege(
                        'sandbox_broker_worker',
                        'public.sandbox_broker_claim_next(text,text,integer)',
                        'EXECUTE'
                    )
                """)
                api_can_claim = await connection.fetchval("""
                    SELECT has_function_privilege(
                        'sandbox_broker_api',
                        'public.sandbox_broker_claim_next(text,text,integer)',
                        'EXECUTE'
                    )
                """)
                worker_can_transition = await connection.fetchval("""
                    SELECT has_function_privilege(
                        'sandbox_broker_worker',
                        'public.sandbox_broker_worker_transition(text,text,text,bigint,text,text)',
                        'EXECUTE'
                    )
                """)
                api_can_transition = await connection.fetchval("""
                    SELECT has_function_privilege(
                        'sandbox_broker_api',
                        'public.sandbox_broker_worker_transition(text,text,text,bigint,text,text)',
                        'EXECUTE'
                    )
                """)
                api_can_cancel = await connection.fetchval("""
                    SELECT has_function_privilege(
                        'sandbox_broker_api',
                        'public.sandbox_broker_cancel_own_job(text)',
                        'EXECUTE'
                    )
                """)
                worker_can_cancel = await connection.fetchval("""
                    SELECT has_function_privilege(
                        'sandbox_broker_worker',
                        'public.sandbox_broker_cancel_own_job(text)',
                        'EXECUTE'
                    )
                """)
                api_role_direct_table_access = await connection.fetchval("""
                    SELECT has_table_privilege(
                        'sandbox_broker_api', 'public.sandbox_broker_jobs', 'SELECT'
                    ) OR has_table_privilege(
                        'sandbox_broker_api', 'public.sandbox_broker_jobs', 'INSERT'
                    ) OR has_table_privilege(
                        'sandbox_broker_api', 'public.sandbox_broker_jobs', 'UPDATE'
                    ) OR has_table_privilege(
                        'sandbox_broker_api', 'public.sandbox_broker_jobs', 'DELETE'
                    )
                """)
                api_role_schema_usage = await connection.fetchval("""
                    SELECT has_schema_privilege('sandbox_broker_api', 'public', 'USAGE')
                """)
                privileged_broker_roles = await connection.fetchval("""
                    SELECT count(*)
                    FROM pg_roles
                    WHERE rolname = ANY(ARRAY[
                        'sandbox_broker_worker', 'sandbox_broker_supervisor',
                        'sandbox_broker_api', 'sandbox_broker_api_owner'
                    ])
                      AND (
                        rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole
                        OR rolreplication OR rolbypassrls
                      )
                """)
                api_owner_memberships = await connection.fetchval("""
                    SELECT count(*)
                    FROM pg_auth_members
                    WHERE roleid = 'sandbox_broker_api_owner'::regrole
                       OR member = 'sandbox_broker_api_owner'::regrole
                """)
                public_execute_grants = await connection.fetchval("""
                    SELECT count(*)
                    FROM pg_proc AS p
                    CROSS JOIN LATERAL aclexplode(
                        COALESCE(p.proacl, acldefault('f', p.proowner))
                    ) AS privilege
                    WHERE p.oid IN (
                        'public.sandbox_broker_get_own_job(text)'::regprocedure,
                        'public.sandbox_broker_accept_own_job(jsonb)'::regprocedure,
                        'public.sandbox_broker_claim_next(text,text,integer)'::regprocedure,
                        'public.sandbox_broker_heartbeat(text,text,text,integer)'::regprocedure,
                        'public.sandbox_broker_worker_transition(text,text,text,bigint,text,text)'::regprocedure,
                        'public.sandbox_broker_cancel_own_job(text)'::regprocedure,
                        'public.sandbox_broker_list_cleanup_pending(integer,timestamptz,text)'::regprocedure
                    )
                      AND privilege.grantee = 0
                      AND privilege.privilege_type = 'EXECUTE'
                """)
                api_owner_privileges = await connection.fetchrow("""
                    SELECT
                        has_table_privilege('sandbox_broker_api_owner', 'public.sandbox_broker_jobs', 'SELECT') AS can_select,
                        has_table_privilege('sandbox_broker_api_owner', 'public.sandbox_broker_jobs', 'INSERT') AS can_insert,
                        has_table_privilege('sandbox_broker_api_owner', 'public.sandbox_broker_jobs', 'UPDATE') AS can_update,
                        has_table_privilege('sandbox_broker_api_owner', 'public.sandbox_broker_jobs', 'DELETE') AS can_delete,
                        has_table_privilege('sandbox_broker_api_owner', 'public.sandbox_broker_tenant_scheduler', 'SELECT') AS can_select_scheduler,
                        has_table_privilege('sandbox_broker_api_owner', 'public.sandbox_broker_tenant_scheduler', 'INSERT') AS can_insert_scheduler,
                        has_table_privilege('sandbox_broker_api_owner', 'public.sandbox_broker_tenant_scheduler', 'UPDATE') AS can_update_scheduler,
                        has_table_privilege('sandbox_broker_api_owner', 'public.sandbox_broker_tenant_scheduler', 'DELETE') AS can_delete_scheduler,
                        has_table_privilege('sandbox_broker_api_owner', 'public.sandbox_broker_tenant_principals', 'INSERT') AS can_insert_principal_map,
                        has_table_privilege('sandbox_broker_api_owner', 'public.sandbox_broker_tenant_principals', 'UPDATE') AS can_update_principal_map,
                        has_table_privilege('sandbox_broker_api_owner', 'public.sandbox_broker_tenant_principals', 'DELETE') AS can_delete_principal_map,
                        has_schema_privilege('sandbox_broker_api_owner', 'public', 'CREATE') AS can_create_in_public,
                        (SELECT NOT rolcanlogin FROM pg_roles WHERE rolname = 'sandbox_broker_api_owner') AS is_no_login
                """)
                if isinstance(own, str):
                    own = json.loads(own)
                if isinstance(after_forged_guc, str):
                    after_forged_guc = json.loads(after_forged_guc)
                self.assertEqual(own["tenant_id"], "tenant-a")
                self.assertIsNone(other)
                self.assertEqual(after_forged_guc["tenant_id"], "tenant-a")
                self.assertFalse(can_read_table)
                self.assertFalse(can_read_principal_map)
                self.assertEqual(function_owner, "sandbox_broker_api_owner")
                self.assertEqual(len(secured_functions), 7)
                self.assertEqual(public_execute_grants, 0)
                cleanup_queue_function = next(
                    item for item in secured_functions
                    if item["proname"] == "sandbox_broker_list_cleanup_pending"
                )
                self.assertEqual(cleanup_queue_function["provolatile"], "s")
                self.assertFalse(worker_can_admit)
                self.assertTrue(api_can_admit)
                self.assertTrue(worker_can_read_own_job)
                self.assertFalse(api_can_read_own_job)
                self.assertFalse(supervisor_can_read_own_job)
                self.assertTrue(supervisor_can_list_cleanup)
                self.assertFalse(worker_can_list_cleanup)
                self.assertFalse(api_can_list_cleanup)
                self.assertFalse(supervisor_can_admit)
                self.assertFalse(supervisor_can_transition)
                self.assertFalse(supervisor_can_cancel)
                self.assertTrue(worker_can_claim)
                self.assertFalse(api_can_claim)
                self.assertTrue(worker_can_transition)
                self.assertFalse(api_can_transition)
                self.assertTrue(api_can_cancel)
                self.assertFalse(worker_can_cancel)
                self.assertFalse(api_role_direct_table_access)
                self.assertTrue(api_role_schema_usage)
                self.assertEqual(privileged_broker_roles, 0)
                self.assertEqual(api_owner_memberships, 0)
                for secured_function in secured_functions:
                    self.assertEqual(secured_function["owner"], "sandbox_broker_api_owner")
                    self.assertTrue(secured_function["prosecdef"])
                    self.assertIn("search_path=pg_catalog", secured_function["proconfig"])
                self.assertEqual(
                    dict(api_owner_privileges),
                    {
                        "can_select": True,
                        "can_insert": True,
                        "can_update": True,
                        "can_delete": False,
                        "can_select_scheduler": True,
                        "can_insert_scheduler": True,
                        "can_update_scheduler": True,
                        "can_delete_scheduler": False,
                        "can_insert_principal_map": False,
                        "can_update_principal_map": False,
                        "can_delete_principal_map": False,
                        "can_create_in_public": False,
                        "is_no_login": True,
                    },
                )

                await connection.execute("RESET app.tenant_id")
                await connection.execute("RESET SESSION AUTHORIZATION")
                self.assertEqual(
                    await connection.fetchval("SELECT session_user"),
                    original_session_user,
                )
                self.assertIn(
                    await connection.fetchval("SELECT current_setting('app.tenant_id', true)"),
                    (None, ""),
                )

                await connection.execute("SET SESSION AUTHORIZATION sandbox_test_tenant_b")
                own_b = await connection.fetchval(
                    "SELECT public.sandbox_broker_get_own_job($1)",
                    "tenant-b-private-job",
                )
                hidden_a = await connection.fetchval(
                    "SELECT public.sandbox_broker_get_own_job($1)",
                    "tenant-a-private-job",
                )
                if isinstance(own_b, str):
                    own_b = json.loads(own_b)
                self.assertEqual(own_b["tenant_id"], "tenant-b")
                self.assertIsNone(hidden_a)
            finally:
                await connection.execute("RESET app.tenant_id")
                await connection.execute("RESET SESSION AUTHORIZATION")


    async def test_worker_claim_procedure_is_scoped_and_hides_plaintext_lease(self):
        await self.store.accept_request(validated_request(
            job_id="claim-api-job", tenant_id="claim-api-tenant",
            idempotency_key="claim-api-idem", request_nonce="claim-api-nonce",
        ))
        async with self.pool.acquire() as connection:
            await connection.execute("""
                DO $roles$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles WHERE rolname = 'sandbox_test_worker_claim'
                    ) THEN
                        CREATE ROLE sandbox_test_worker_claim LOGIN;
                    END IF;
                END;
                $roles$;
                GRANT sandbox_broker_worker TO sandbox_test_worker_claim;
            """)
            original_session_user = await connection.fetchval("SELECT session_user")
            try:
                await connection.execute("SET SESSION AUTHORIZATION sandbox_test_worker_claim")
                can_read_jobs = await connection.fetchval("""
                    SELECT has_table_privilege(
                        session_user, 'public.sandbox_broker_jobs', 'SELECT'
                    )
                """)
                can_write_jobs = await connection.fetchval("""
                    SELECT
                        has_table_privilege(
                            session_user, 'public.sandbox_broker_jobs', 'INSERT'
                        ) OR has_table_privilege(
                            session_user, 'public.sandbox_broker_jobs', 'UPDATE'
                        ) OR has_table_privilege(
                            session_user, 'public.sandbox_broker_jobs', 'DELETE'
                        )
                """)
                self.assertFalse(can_read_jobs)
                self.assertFalse(can_write_jobs)
                claimed = await connection.fetchval(
                    "SELECT public.sandbox_broker_claim_next($1, $2, 60)",
                    "worker-claim-1", "d" * 64,
                )
                if isinstance(claimed, str):
                    claimed = json.loads(claimed)
                self.assertEqual(claimed["record"]["job_id"], "claim-api-job")
                self.assertEqual(claimed["record"]["tenant_id"], "claim-api-tenant")
                self.assertEqual(claimed["attempt_count"], 1)
                self.assertFalse(claimed["cancel_requested"])
                self.assertNotIn("lease_token", claimed)
                self.assertNotIn("lease_token_hash", claimed)
                with self.assertRaises(Exception) as null_claim_lease:
                    await connection.fetchval(
                        "SELECT public.sandbox_broker_claim_next($1, $2, $3)",
                        "worker-claim-1", "d" * 64, None,
                    )
                self.assertEqual(
                    getattr(null_claim_lease.exception, "sqlstate", None), "22023"
                )
                self.assertIsNotNone(claimed["lease_expires_at"])
                self.assertIsNotNone(claimed["lease_deadline_at"])
                for attempt in (2, 3):
                    await connection.execute("RESET SESSION AUTHORIZATION")
                    await connection.execute("""
                        UPDATE sandbox_broker_jobs
                        SET lease_expires_at = now() - interval '1 second'
                        WHERE job_id = 'claim-api-job'
                    """)
                    await connection.execute(
                        "SET SESSION AUTHORIZATION sandbox_test_worker_claim"
                    )
                    claimed = await connection.fetchval(
                        "SELECT public.sandbox_broker_claim_next($1, $2, 60)",
                        "worker-claim-1", "d" * 64,
                    )
                    if isinstance(claimed, str):
                        claimed = json.loads(claimed)
                    self.assertEqual(claimed["attempt_count"], attempt)
                await connection.execute("RESET SESSION AUTHORIZATION")
                await connection.execute("""
                    UPDATE sandbox_broker_jobs
                    SET lease_expires_at = now() - interval '1 second'
                    WHERE job_id = 'claim-api-job'
                """)
                await connection.execute(
                    "SET SESSION AUTHORIZATION sandbox_test_worker_claim"
                )
                exhausted = await connection.fetchval(
                    "SELECT public.sandbox_broker_claim_next($1, $2, 60)",
                    "worker-claim-1", "e" * 64,
                )
                self.assertIsNone(exhausted)
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")
            self.assertEqual(await connection.fetchval("SELECT session_user"), original_session_user)
            row = await connection.fetchrow("""
                SELECT lease_owner, lease_token_hash, attempt_count
                FROM sandbox_broker_jobs WHERE job_id = 'claim-api-job'
            """)
            scheduler = await connection.fetchrow("""
                SELECT total_claims FROM sandbox_broker_tenant_scheduler
                WHERE tenant_id = 'claim-api-tenant'
            """)
        self.assertEqual(row["lease_owner"], "worker-claim-1")
        self.assertEqual(row["lease_token_hash"], "d" * 64)
        self.assertEqual(row["attempt_count"], 3)
        self.assertEqual(scheduler["total_claims"], 3)

    async def test_tenant_cancel_is_scoped_and_claimed_job_requires_worker_ack(self):
        await self.store.accept_request(validated_request(
            job_id="tenant-cancel-claimed", tenant_id="tenant-cancel-a",
            idempotency_key="tenant-cancel-claimed-idem",
            request_nonce="tenant-cancel-claimed-nonce",
        ))
        claimed = await self.store.claim_next(
            worker_id="worker-cancel-ack", lease_seconds=60
        )
        self.assertIsNotNone(claimed)
        await self.store.accept_request(validated_request(
            job_id="tenant-cancel-queued", tenant_id="tenant-cancel-a",
            idempotency_key="tenant-cancel-queued-idem",
            request_nonce="tenant-cancel-queued-nonce",
        ))

        async with self.pool.acquire() as connection:
            await connection.execute("""
                DO $roles$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles WHERE rolname = 'sandbox_test_api_cancel_a'
                    ) THEN
                        CREATE ROLE sandbox_test_api_cancel_a LOGIN;
                    END IF;
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles WHERE rolname = 'sandbox_test_api_cancel_b'
                    ) THEN
                        CREATE ROLE sandbox_test_api_cancel_b LOGIN;
                    END IF;
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles WHERE rolname = 'sandbox_test_worker_cancel'
                    ) THEN
                        CREATE ROLE sandbox_test_worker_cancel LOGIN;
                    END IF;
                END;
                $roles$;
                GRANT sandbox_broker_api TO sandbox_test_api_cancel_a, sandbox_test_api_cancel_b;
                GRANT sandbox_broker_worker TO sandbox_test_worker_cancel;
            """)
            await connection.execute("""
                INSERT INTO sandbox_broker_tenant_principals(database_role, tenant_id)
                VALUES ('sandbox_test_api_cancel_a', 'tenant-cancel-a'),
                       ('sandbox_test_api_cancel_b', 'tenant-cancel-b')
                ON CONFLICT (database_role) DO UPDATE SET tenant_id = EXCLUDED.tenant_id
            """)

            await connection.execute(
                "SET SESSION AUTHORIZATION sandbox_test_api_cancel_b"
            )
            try:
                wrong_tenant = await connection.fetchval(
                    "SELECT public.sandbox_broker_cancel_own_job($1)",
                    "tenant-cancel-queued",
                )
                self.assertFalse(wrong_tenant)
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")

            await connection.execute(
                "SET SESSION AUTHORIZATION sandbox_test_api_cancel_a"
            )
            try:
                queued_cancelled = await connection.fetchval(
                    "SELECT public.sandbox_broker_cancel_own_job($1)",
                    "tenant-cancel-queued",
                )
                self.assertTrue(queued_cancelled)
                repeated_terminal_cancel = await connection.fetchval(
                    "SELECT public.sandbox_broker_cancel_own_job($1)",
                    "tenant-cancel-queued",
                )
                self.assertFalse(repeated_terminal_cancel)
                active_cancelled = await connection.fetchval(
                    "SELECT public.sandbox_broker_cancel_own_job($1)",
                    claimed["record"]["job_id"],
                )
                self.assertTrue(active_cancelled)
                repeated_active_cancel = await connection.fetchval(
                    "SELECT public.sandbox_broker_cancel_own_job($1)",
                    claimed["record"]["job_id"],
                )
                self.assertTrue(repeated_active_cancel)
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")

            queued = await connection.fetchrow("""
                SELECT state, revision, cancel_requested, cancel_requested_at,
                       cancellation_deadline_at
                FROM sandbox_broker_jobs WHERE job_id = 'tenant-cancel-queued'
            """)
            self.assertEqual((queued["state"], queued["revision"]), ("CANCELLED", 1))
            self.assertTrue(queued["cancel_requested"])
            self.assertIsNotNone(queued["cancel_requested_at"])
            self.assertIsNotNone(queued["cancellation_deadline_at"])

            active = await connection.fetchrow("""
                SELECT state, revision, cancel_requested
                FROM sandbox_broker_jobs WHERE job_id = $1
            """, claimed["record"]["job_id"])
            self.assertEqual((active["state"], active["revision"]), ("QUEUED", 0))
            self.assertTrue(active["cancel_requested"])

            await connection.execute(
                "SET SESSION AUTHORIZATION sandbox_test_worker_cancel"
            )
            try:
                handed_off = await connection.fetchval(
                    "SELECT public.sandbox_broker_worker_transition($1, $2, $3, $4, $5, $6)",
                    claimed["record"]["job_id"],
                    "worker-cancel-ack",
                    hashlib.sha256(claimed["lease_token"].encode("utf-8")).hexdigest(),
                    0,
                    "CLEANUP_PENDING",
                    "CANCELLED",
                )
                if isinstance(handed_off, str):
                    handed_off = json.loads(handed_off)
                self.assertEqual(handed_off["state"], "CLEANUP_PENDING")
                self.assertEqual(handed_off["revision"], 1)
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")

    async def test_worker_transition_is_lease_fenced_and_hands_off_cleanup(self):
        await self.store.accept_request(validated_request(
            job_id="transition-api-job", tenant_id="transition-api-tenant",
            idempotency_key="transition-api-idem", request_nonce="transition-api-nonce",
        ))
        async with self.pool.acquire() as connection:
            await connection.execute("""
                DO $roles$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles WHERE rolname = 'sandbox_test_worker_transition'
                    ) THEN
                        CREATE ROLE sandbox_test_worker_transition LOGIN;
                    END IF;
                END;
                $roles$;
                GRANT sandbox_broker_worker TO sandbox_test_worker_transition;
            """)
            await connection.execute(
                "SET SESSION AUTHORIZATION sandbox_test_worker_transition"
            )
            try:
                claimed = await connection.fetchval(
                    "SELECT public.sandbox_broker_claim_next($1, $2, 60)",
                    "worker-transition-1", "a" * 64,
                )
                if isinstance(claimed, str):
                    claimed = json.loads(claimed)
                self.assertEqual(claimed["attempt_count"], 1)

                progressed = await connection.fetchval(
                    "SELECT public.sandbox_broker_worker_transition($1, $2, $3, $4, $5, $6)",
                    "transition-api-job", "worker-transition-1", "a" * 64,
                    0, "VALIDATING", None,
                )
                if isinstance(progressed, str):
                    progressed = json.loads(progressed)
                self.assertEqual(progressed["state"], "VALIDATING")
                self.assertEqual(progressed["revision"], 1)

                with self.assertRaises(Exception) as stale_revision:
                    await connection.fetchval(
                        "SELECT public.sandbox_broker_worker_transition($1, $2, $3, $4, $5, $6)",
                        "transition-api-job", "worker-transition-1", "a" * 64,
                        0, "STARTING", None,
                    )
                self.assertEqual(
                    getattr(stale_revision.exception, "sqlstate", None), "40001"
                )

                with self.assertRaises(Exception) as forged_pass:
                    await connection.fetchval(
                        "SELECT public.sandbox_broker_worker_transition($1, $2, $3, $4, $5, $6)",
                        "transition-api-job", "worker-transition-1", "a" * 64,
                        1, "CLEANUP_PENDING", "PASS",
                    )
                self.assertEqual(
                    getattr(forged_pass.exception, "sqlstate", None), "22023"
                )

                for revision, state in (
                    (1, "STARTING"), (2, "RUNNING"), (3, "COLLECTING")
                ):
                    progressed = await connection.fetchval(
                        "SELECT public.sandbox_broker_worker_transition($1, $2, $3, $4, $5, $6)",
                        "transition-api-job", "worker-transition-1", "a" * 64,
                        revision, state, None,
                    )
                    if isinstance(progressed, str):
                        progressed = json.loads(progressed)
                    self.assertEqual(progressed["revision"], revision + 1)

                handed_off = await connection.fetchval(
                    "SELECT public.sandbox_broker_worker_transition($1, $2, $3, $4, $5, $6)",
                    "transition-api-job", "worker-transition-1", "a" * 64,
                    4, "CLEANUP_PENDING", "FAIL",
                )
                if isinstance(handed_off, str):
                    handed_off = json.loads(handed_off)
                self.assertEqual(handed_off["state"], "CLEANUP_PENDING")
                self.assertEqual(handed_off["revision"], 5)
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")

            stored = await connection.fetchrow("""
                SELECT state, revision, outcome_candidate, lease_owner,
                       lease_token_hash, lease_expires_at, lease_deadline_at
                FROM sandbox_broker_jobs WHERE job_id = 'transition-api-job'
            """)
            self.assertEqual(stored["state"], "CLEANUP_PENDING")
            self.assertEqual(stored["revision"], 5)
            self.assertEqual(stored["outcome_candidate"], "FAIL")
            self.assertIsNone(stored["lease_owner"])
            self.assertIsNone(stored["lease_token_hash"])
            self.assertIsNone(stored["lease_expires_at"])
            self.assertIsNone(stored["lease_deadline_at"])

    async def test_worker_transition_uses_wall_clock_after_transaction_wait(self):
        await self.store.accept_request(validated_request(
            job_id="transition-wall-clock-job",
            tenant_id="transition-wall-clock-tenant",
            idempotency_key="transition-wall-clock-idem",
            request_nonce="transition-wall-clock-nonce",
        ))
        async with self.pool.acquire() as connection:
            await connection.execute("""
                DO $roles$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles
                        WHERE rolname = 'sandbox_test_worker_wall_clock'
                    ) THEN
                        CREATE ROLE sandbox_test_worker_wall_clock LOGIN;
                    END IF;
                END;
                $roles$;
                GRANT sandbox_broker_worker TO sandbox_test_worker_wall_clock;
            """)
            await connection.execute(
                "SET SESSION AUTHORIZATION sandbox_test_worker_wall_clock"
            )
            try:
                claimed = await connection.fetchval(
                    "SELECT public.sandbox_broker_claim_next($1, $2, 60)",
                    "worker-wall-clock-1", "b" * 64,
                )
                if isinstance(claimed, str):
                    claimed = json.loads(claimed)
                self.assertEqual(claimed["attempt_count"], 1)

                await connection.execute("RESET SESSION AUTHORIZATION")
                await connection.execute("""
                    UPDATE public.sandbox_broker_jobs
                    SET lease_expires_at = clock_timestamp() + interval '1 second'
                    WHERE job_id = 'transition-wall-clock-job'
                """)
                await connection.execute(
                    "SET SESSION AUTHORIZATION sandbox_test_worker_wall_clock"
                )
                async with connection.transaction():
                    await connection.fetchval("SELECT pg_sleep(1.1)")
                    transition = await connection.fetchval(
                        "SELECT public.sandbox_broker_worker_transition($1, $2, $3, $4, $5, $6)",
                        "transition-wall-clock-job",
                        "worker-wall-clock-1",
                        "b" * 64,
                        0,
                        "VALIDATING",
                        None,
                    )
                self.assertIsNone(transition)
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")

            stored = await connection.fetchrow("""
                SELECT state, revision
                FROM public.sandbox_broker_jobs
                WHERE job_id = 'transition-wall-clock-job'
            """)
            self.assertEqual((stored["state"], stored["revision"]), ("QUEUED", 0))

    async def test_worker_heartbeat_requires_live_matching_lease(self):
        await self.store.accept_request(validated_request(
            job_id="heartbeat-api-job", tenant_id="heartbeat-api-tenant",
            idempotency_key="heartbeat-api-idem", request_nonce="heartbeat-api-nonce",
        ))
        async with self.pool.acquire() as connection:
            await connection.execute("""
                DO $roles$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles WHERE rolname = 'sandbox_test_worker_heartbeat'
                    ) THEN
                        CREATE ROLE sandbox_test_worker_heartbeat LOGIN;
                    END IF;
                END;
                $roles$;
                GRANT sandbox_broker_worker TO sandbox_test_worker_heartbeat;
            """)
            await connection.execute(
                "SET SESSION AUTHORIZATION sandbox_test_worker_heartbeat"
            )
            try:
                claimed = await connection.fetchval(
                    "SELECT public.sandbox_broker_claim_next($1, $2, 60)",
                    "worker-heartbeat-1", "f" * 64,
                )
                if isinstance(claimed, str):
                    claimed = json.loads(claimed)
                heartbeat = await connection.fetchval(
                    "SELECT public.sandbox_broker_heartbeat($1, $2, $3, 120)",
                    "heartbeat-api-job", "worker-heartbeat-1", "f" * 64,
                )
                if isinstance(heartbeat, str):
                    heartbeat = json.loads(heartbeat)
                self.assertIsNotNone(heartbeat)
                self.assertFalse(heartbeat["cancel_requested"])
                with self.assertRaises(Exception) as null_heartbeat_lease:
                    await connection.fetchval(
                        "SELECT public.sandbox_broker_heartbeat($1, $2, $3, $4)",
                        "heartbeat-api-job", "worker-heartbeat-1", "f" * 64, None,
                    )
                self.assertEqual(
                    getattr(null_heartbeat_lease.exception, "sqlstate", None), "22023"
                )
                wrong_worker = await connection.fetchval(
                    "SELECT public.sandbox_broker_heartbeat($1, $2, $3, 120)",
                    "heartbeat-api-job", "worker-impostor", "f" * 64,
                )
                wrong_token = await connection.fetchval(
                    "SELECT public.sandbox_broker_heartbeat($1, $2, $3, 120)",
                    "heartbeat-api-job", "worker-heartbeat-1", "0" * 64,
                )
                self.assertIsNone(wrong_worker)
                self.assertIsNone(wrong_token)
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")
            await connection.execute("""
                UPDATE sandbox_broker_jobs
                SET lease_expires_at = now() - interval '1 second'
                WHERE job_id = 'heartbeat-api-job'
            """)
            await connection.execute(
                "SET SESSION AUTHORIZATION sandbox_test_worker_heartbeat"
            )
            try:
                expired = await connection.fetchval(
                    "SELECT public.sandbox_broker_heartbeat($1, $2, $3, 120)",
                    "heartbeat-api-job", "worker-heartbeat-1", "f" * 64,
                )
                self.assertIsNone(expired)
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")

    async def test_unmapped_principal_and_direct_writes_are_denied(self):
        async with self.pool.acquire() as connection:
            await connection.execute("""
                DO $roles$
                BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sandbox_test_unmapped') THEN
                        CREATE ROLE sandbox_test_unmapped LOGIN;
                    END IF;
                END;
                $roles$;
                GRANT sandbox_broker_worker TO sandbox_test_unmapped;
            """)
            await connection.execute("SET SESSION AUTHORIZATION sandbox_test_unmapped")
            try:
                with self.assertRaises(Exception) as denied:
                    await connection.fetchval(
                        "SELECT public.sandbox_broker_get_own_job($1)",
                        "does-not-matter",
                    )
                self.assertEqual(getattr(denied.exception, "sqlstate", None), "42501")
                with self.assertRaises(Exception) as admission_denied:
                    await connection.fetchval(
                        "SELECT * FROM public.sandbox_broker_accept_own_job($1::jsonb)",
                        json.dumps(create_job_record(validated_request(
                            job_id="worker-forged-admission",
                            tenant_id="tenant-forged",
                            idempotency_key="worker-forged-idem",
                            request_nonce="worker-forged-nonce",
                        ))),
                    )
                self.assertEqual(
                    getattr(admission_denied.exception, "sqlstate", None),
                    "42501",
                )
                for statement in (
                    "INSERT INTO public.sandbox_broker_tenant_principals(database_role, tenant_id) VALUES ('sandbox_test_unmapped', 'tenant-forged')",
                    "UPDATE public.sandbox_broker_tenant_principals SET tenant_id = 'tenant-forged' WHERE database_role = 'sandbox_test_tenant_a'",
                    "DELETE FROM public.sandbox_broker_tenant_principals WHERE database_role = 'sandbox_test_tenant_a'",
                    "INSERT INTO public.sandbox_broker_jobs(job_id, tenant_id, idempotency_key, request_nonce, request_fingerprint, state, revision, record) VALUES ('forged', 'tenant-forged', 'forged', 'forged', 'forged', 'QUEUED', 0, '{}'::jsonb)",
                    "UPDATE public.sandbox_broker_jobs SET state = 'FAIL' WHERE job_id = 'tenant-a-api-job'",
                    "DELETE FROM public.sandbox_broker_jobs WHERE job_id = 'tenant-a-api-job'",
                ):
                    with self.assertRaises(Exception) as write_denied:
                        await connection.execute(statement)
                    self.assertEqual(
                        getattr(write_denied.exception, "sqlstate", None),
                        "42501",
                    )
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")


    async def test_tenant_bound_admission_api_creates_idempotently_and_rejects_spoofing(self):
        record = create_job_record(validated_request(
            job_id="tenant-a-api-job",
            tenant_id="tenant-a",
            idempotency_key="tenant-a-api-idem",
            request_nonce="tenant-a-api-nonce",
        ))
        async with self.pool.acquire() as connection:
            await connection.execute("""
                DO $roles$
                BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sandbox_test_tenant_a') THEN
                        CREATE ROLE sandbox_test_tenant_a LOGIN;
                    END IF;
                END;
                $roles$;
                REVOKE sandbox_broker_worker FROM sandbox_test_tenant_a;
                GRANT sandbox_broker_api TO sandbox_test_tenant_a;
            """)
            await connection.execute("""
                INSERT INTO sandbox_broker_tenant_principals(database_role, tenant_id)
                VALUES ('sandbox_test_tenant_a', 'tenant-a')
                ON CONFLICT (database_role) DO UPDATE SET tenant_id = EXCLUDED.tenant_id
            """)
            await connection.execute("SET SESSION AUTHORIZATION sandbox_test_tenant_a")
            try:
                direct_table_access = await connection.fetchval("""
                    SELECT
                        has_table_privilege(
                            session_user, 'public.sandbox_broker_jobs', 'SELECT'
                        ) OR has_table_privilege(
                            session_user, 'public.sandbox_broker_jobs', 'INSERT'
                        ) OR has_table_privilege(
                            session_user, 'public.sandbox_broker_jobs', 'UPDATE'
                        ) OR has_table_privilege(
                            session_user, 'public.sandbox_broker_tenant_scheduler', 'SELECT'
                        ) OR has_table_privilege(
                            session_user, 'public.sandbox_broker_tenant_scheduler', 'INSERT'
                        ) OR has_table_privilege(
                            session_user, 'public.sandbox_broker_tenant_principals', 'SELECT'
                        ) OR has_table_privilege(
                            session_user, 'public.sandbox_broker_tenant_principals', 'UPDATE'
                        )
                """)
                self.assertFalse(direct_table_access)
                with self.assertRaises(Exception) as mapping_write_denied:
                    await connection.execute(
                        "UPDATE public.sandbox_broker_tenant_principals "
                        "SET tenant_id = 'tenant-forged' "
                        "WHERE database_role = 'sandbox_test_tenant_a'"
                    )
                self.assertEqual(
                    getattr(mapping_write_denied.exception, "sqlstate", None),
                    "42501",
                )
                first = await connection.fetchrow(
                    "SELECT * FROM public.sandbox_broker_accept_own_job($1::jsonb)",
                    json.dumps(record),
                )
                second = await connection.fetchrow(
                    "SELECT * FROM public.sandbox_broker_accept_own_job($1::jsonb)",
                    json.dumps(record),
                )
                first_record = json.loads(first["job_record"]) if isinstance(first["job_record"], str) else first["job_record"]
                second_record = json.loads(second["job_record"]) if isinstance(second["job_record"], str) else second["job_record"]
                self.assertTrue(first["created"])
                self.assertFalse(second["created"])
                self.assertEqual(first_record, record)
                self.assertEqual(second_record, record)

                changed = create_job_record(validated_request(
                    job_id="tenant-a-api-job-changed",
                    tenant_id="tenant-a",
                    idempotency_key="tenant-a-api-idem",
                    request_nonce="tenant-a-api-nonce-changed",
                    project_digest="d" * 64,
                ))
                with self.assertRaises(Exception) as conflict:
                    await connection.fetchrow(
                        "SELECT * FROM public.sandbox_broker_accept_own_job($1::jsonb)",
                        json.dumps(changed),
                    )
                self.assertEqual(getattr(conflict.exception, "sqlstate", None), "23505")

                forged = create_job_record(validated_request(
                    job_id="tenant-b-forged-job",
                    tenant_id="tenant-b",
                    idempotency_key="tenant-b-forged-idem",
                    request_nonce="tenant-b-forged-nonce",
                ))
                with self.assertRaises(Exception) as denied:
                    await connection.fetchrow(
                        "SELECT * FROM public.sandbox_broker_accept_own_job($1::jsonb)",
                        json.dumps(forged),
                    )
                self.assertEqual(getattr(denied.exception, "sqlstate", None), "42501")

                missing_field = dict(record)
                missing_field.pop("harness_version")
                with self.assertRaises(Exception) as malformed:
                    await connection.fetchrow(
                        "SELECT * FROM public.sandbox_broker_accept_own_job($1::jsonb)",
                        json.dumps(missing_field),
                    )
                self.assertEqual(getattr(malformed.exception, "sqlstate", None), "22023")

                wrong_type = dict(record)
                wrong_type["bundle_size_bytes"] = "1024"
                with self.assertRaises(Exception) as wrong_typed:
                    await connection.fetchrow(
                        "SELECT * FROM public.sandbox_broker_accept_own_job($1::jsonb)",
                        json.dumps(wrong_type),
                    )
                self.assertEqual(getattr(wrong_typed.exception, "sqlstate", None), "22023")

                for index in (2, 3):
                    extra = create_job_record(validated_request(
                        job_id=f"tenant-a-api-job-{index}",
                        tenant_id="tenant-a",
                        idempotency_key=f"tenant-a-api-idem-{index}",
                        request_nonce=f"tenant-a-api-nonce-{index}",
                    ))
                    accepted = await connection.fetchrow(
                        "SELECT * FROM public.sandbox_broker_accept_own_job($1::jsonb)",
                        json.dumps(extra),
                    )
                    self.assertTrue(accepted["created"])

                over_quota = create_job_record(validated_request(
                    job_id="tenant-a-api-job-over",
                    tenant_id="tenant-a",
                    idempotency_key="tenant-a-api-idem-over",
                    request_nonce="tenant-a-api-nonce-over",
                ))
                with self.assertRaises(Exception) as quota:
                    await connection.fetchrow(
                        "SELECT * FROM public.sandbox_broker_accept_own_job($1::jsonb)",
                        json.dumps(over_quota),
                    )
                self.assertEqual(getattr(quota.exception, "sqlstate", None), "54000")
                retry_when_full = await connection.fetchrow(
                    "SELECT * FROM public.sandbox_broker_accept_own_job($1::jsonb)",
                    json.dumps(record),
                )
                self.assertFalse(retry_when_full["created"])
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")

        stored = await self.store.get_job(
            tenant_id="tenant-a", job_id="tenant-a-api-job"
        )
        self.assertEqual(stored, record)
        async with self.pool.acquire() as connection:
            scheduler_rows = await connection.fetchval(
                "SELECT count(*) FROM sandbox_broker_tenant_scheduler WHERE tenant_id = $1",
                "tenant-a",
            )
        self.assertEqual(scheduler_rows, 1)


    async def test_cleanup_finalization_journal_is_bound_and_append_only(self):
        request = validated_request(
            job_id="cleanup-audit-job",
            tenant_id="cleanup-audit-tenant",
            idempotency_key="cleanup-audit-idem",
            request_nonce="cleanup-audit-nonce",
        )
        await self.store.accept_request(request)
        claim = await self.store.claim_next(
            worker_id="cleanup-audit-worker", lease_seconds=60,
        )
        await self.store.transition_with_lease(
            tenant_id="cleanup-audit-tenant",
            job_id="cleanup-audit-job",
            worker_id="cleanup-audit-worker",
            lease_token=claim["lease_token"],
            next_state="CLEANUP_PENDING",
            expected_revision=0,
            outcome_candidate="FAIL",
        )

        async with self.pool.acquire() as connection:
            await connection.execute("""
                INSERT INTO public.sandbox_broker_resources (
                    resource_key, job_id, provider, account_scope, resource_id,
                    idempotency_key, lifecycle_state, revision
                )
                VALUES (
                    'cleanup-audit-resource', 'cleanup-audit-job',
                    'provider-audit', 'account-audit', 'runtime-audit',
                    'idempotency-audit', 'TERMINATION_REQUESTED', 1
                )
            """)
            observation_id = await connection.fetchval("""
                INSERT INTO public.sandbox_broker_provider_observations (
                    resource_key, job_id, provider, account_scope, resource_id,
                    status, observed_at, authoritative, provider_request_ref,
                    response_digest, adapter_version, verification_policy_version
                )
                VALUES (
                    'cleanup-audit-resource', 'cleanup-audit-job',
                    'provider-audit', 'account-audit', 'runtime-audit',
                    'TERMINATED', $1, TRUE, 'request-audit',
                    $2, 'adapter-audit-v1', 'policy-audit-v1'
                )
                RETURNING observation_id
            """, NOW, "a" * 64)
            insert_finalization = """
                INSERT INTO public.sandbox_broker_cleanup_finalizations (
                    job_id, resource_key, provider, account_scope, resource_id,
                    observation_id, observed_status, authoritative,
                    outcome_candidate, final_state, cleanup_revision,
                    resource_revision, supervisor_id
                )
                VALUES (
                    'cleanup-audit-job', 'cleanup-audit-resource',
                    'provider-audit', 'account-audit', 'runtime-audit',
                    $1, $2, TRUE, $3, $4, 1, 1,
                    'cleanup-audit-supervisor'
                )
            """
            with self.assertRaises(Exception) as mismatched_observation:
                await connection.execute(
                    insert_finalization, observation_id, "ABSENT", "FAIL", "FAIL"
                )
            self.assertEqual(
                getattr(mismatched_observation.exception, "sqlstate", None), "23503"
            )
            with self.assertRaises(Exception) as mismatched_candidate:
                await connection.execute(
                    insert_finalization, observation_id, "TERMINATED", "TIMEOUT", "FAIL"
                )
            self.assertEqual(
                getattr(mismatched_candidate.exception, "sqlstate", None), "23514"
            )
            await connection.execute(
                insert_finalization, observation_id, "TERMINATED", "FAIL", "FAIL"
            )

            journal = await connection.fetchrow("""
                SELECT f.job_id, f.final_state, f.outcome_candidate,
                       f.observation_id, o.response_digest,
                       o.adapter_version, o.verification_policy_version
                FROM public.sandbox_broker_cleanup_finalizations AS f
                JOIN public.sandbox_broker_provider_observations AS o
                  ON o.observation_id = f.observation_id
                 AND o.resource_key = f.resource_key
                 AND o.job_id = f.job_id
                 AND o.provider = f.provider
                 AND o.account_scope = f.account_scope
                 AND o.resource_id = f.resource_id
                 AND o.status = f.observed_status
                 AND o.authoritative = f.authoritative
                WHERE f.job_id = 'cleanup-audit-job'
            """)
            self.assertEqual(journal["final_state"], "FAIL")
            self.assertEqual(journal["outcome_candidate"], "FAIL")
            self.assertEqual(journal["observation_id"], observation_id)
            self.assertEqual(journal["response_digest"].strip(), "a" * 64)
            self.assertEqual(journal["adapter_version"], "adapter-audit-v1")
            self.assertEqual(
                journal["verification_policy_version"], "policy-audit-v1"
            )

            # The evidence and its finalization reference cannot be rewritten
            # or deleted, even by the privileged migration/test connection.
            for statement in (
                "UPDATE public.sandbox_broker_provider_observations "
                "SET status = 'UNKNOWN' WHERE observation_id = $1",
                "DELETE FROM public.sandbox_broker_provider_observations "
                "WHERE observation_id = $1",
            ):
                with self.assertRaises(Exception) as immutable_observation:
                    await connection.execute(statement, observation_id)
                self.assertEqual(
                    getattr(immutable_observation.exception, "sqlstate", None),
                    "55000",
                )

            for statement in (
                "UPDATE public.sandbox_broker_cleanup_finalizations "
                "SET final_state = 'TIMEOUT' WHERE job_id = $1",
                "DELETE FROM public.sandbox_broker_cleanup_finalizations "
                "WHERE job_id = $1",
            ):
                with self.assertRaises(Exception) as immutable_finalization:
                    await connection.execute(statement, "cleanup-audit-job")
                self.assertEqual(
                    getattr(immutable_finalization.exception, "sqlstate", None),
                    "55000",
                )

            self.assertTrue(await connection.fetchval("""
                SELECT has_table_privilege(
                    'sandbox_broker_cleanup_owner',
                    'public.sandbox_broker_cleanup_finalizations', 'INSERT'
                )
            """))
            for privilege in ("UPDATE", "DELETE"):
                self.assertFalse(await connection.fetchval("""
                    SELECT has_table_privilege(
                        'sandbox_broker_cleanup_owner',
                        'public.sandbox_broker_cleanup_finalizations', $1
                    )
                """, privilege))
            self.assertFalse(await connection.fetchval("""
                SELECT has_table_privilege(
                    'sandbox_broker_supervisor',
                    'public.sandbox_broker_cleanup_finalizations', 'INSERT'
                )
            """))
            self.assertFalse(await connection.fetchval("""
                SELECT has_table_privilege(
                    'sandbox_broker_worker',
                    'public.sandbox_broker_cleanup_finalizations', 'INSERT'
                )
            """))

    async def test_cleanup_finalization_trigger_recognizes_definer_session_supervisor(self):
        # Build two cleanup-pending jobs using the ordinary worker lease path.
        for index in range(2):
            job_id = f"definer-finalize-{index}"
            tenant_id = f"definer-tenant-{index}"
            await self.store.accept_request(validated_request(
                job_id=job_id,
                tenant_id=tenant_id,
                idempotency_key=f"definer-idem-{index}",
                request_nonce=f"definer-nonce-{index}",
            ))
            claim = await self.store.claim_next(
                worker_id=f"definer-worker-{index}", lease_seconds=60,
            )
            await self.store.transition_with_lease(
                tenant_id=tenant_id,
                job_id=job_id,
                worker_id=f"definer-worker-{index}",
                lease_token=claim["lease_token"],
                next_state="CLEANUP_PENDING",
                expected_revision=0,
                outcome_candidate="FAIL",
            )

        async with self.pool.acquire() as connection:
            await connection.execute("""
                DO $roles$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles
                        WHERE rolname = 'sandbox_test_definer_supervisor'
                    ) THEN
                        CREATE ROLE sandbox_test_definer_supervisor LOGIN;
                    END IF;
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles
                        WHERE rolname = 'sandbox_test_definer_worker'
                    ) THEN
                        CREATE ROLE sandbox_test_definer_worker LOGIN;
                    END IF;
                END;
                $roles$;
                GRANT sandbox_broker_supervisor TO sandbox_test_definer_supervisor;
                GRANT sandbox_broker_worker TO sandbox_test_definer_worker;
            """)
            await connection.execute("""
                CREATE OR REPLACE FUNCTION public.sandbox_test_definer_finalize(
                    p_job_id TEXT
                )
                RETURNS BOOLEAN
                LANGUAGE plpgsql
                SECURITY DEFINER
                SET search_path = pg_catalog
                AS $test_finalize$
                BEGIN
                    UPDATE public.sandbox_broker_jobs
                    SET state = 'FAIL',
                        outcome_candidate = NULL,
                        revision = revision + 1,
                        record = jsonb_set(
                            jsonb_set(record, '{state}', to_jsonb('FAIL'::text)),
                            '{revision}', to_jsonb(revision + 1)
                        ),
                        updated_at = clock_timestamp()
                    WHERE job_id = p_job_id
                      AND state = 'CLEANUP_PENDING';
                    RETURN FOUND;
                END;
                $test_finalize$;
                GRANT CREATE ON SCHEMA public TO sandbox_broker_cleanup_owner;
                ALTER FUNCTION public.sandbox_test_definer_finalize(TEXT)
                    OWNER TO sandbox_broker_cleanup_owner;
                REVOKE CREATE ON SCHEMA public FROM sandbox_broker_cleanup_owner;
                REVOKE ALL ON FUNCTION public.sandbox_test_definer_finalize(TEXT)
                    FROM PUBLIC;
                GRANT EXECUTE ON FUNCTION public.sandbox_test_definer_finalize(TEXT)
                    TO sandbox_test_definer_supervisor, sandbox_test_definer_worker;
                CREATE OR REPLACE FUNCTION public.sandbox_test_definer_rewrite_candidate(
                    p_job_id TEXT
                )
                RETURNS BOOLEAN
                LANGUAGE plpgsql
                SECURITY DEFINER
                SET search_path = pg_catalog
                AS $test_rewrite_candidate$
                BEGIN
                    UPDATE public.sandbox_broker_jobs
                    SET outcome_candidate = 'TIMEOUT'
                    WHERE job_id = p_job_id
                      AND state = 'CLEANUP_PENDING';
                    RETURN FOUND;
                END;
                $test_rewrite_candidate$;
                ALTER FUNCTION public.sandbox_test_definer_rewrite_candidate(TEXT)
                    OWNER TO sandbox_broker_cleanup_owner;
                REVOKE ALL ON FUNCTION public.sandbox_test_definer_rewrite_candidate(TEXT)
                    FROM PUBLIC;
                GRANT EXECUTE ON FUNCTION public.sandbox_test_definer_rewrite_candidate(TEXT)
                    TO sandbox_test_definer_supervisor;

                CREATE OR REPLACE FUNCTION public.sandbox_test_definer_reopen(
                    p_job_id TEXT
                )
                RETURNS BOOLEAN
                LANGUAGE plpgsql
                SECURITY DEFINER
                SET search_path = pg_catalog
                AS $test_reopen$
                BEGIN
                    UPDATE public.sandbox_broker_jobs
                    SET state = 'CLEANUP_PENDING',
                        revision = revision + 1,
                        record = jsonb_set(
                            jsonb_set(
                                record,
                                '{state}',
                                to_jsonb('CLEANUP_PENDING'::text)
                            ),
                            '{revision}', to_jsonb(revision + 1)
                        ),
                        updated_at = clock_timestamp()
                    WHERE job_id = p_job_id;
                    RETURN FOUND;
                END;
                $test_reopen$;
                ALTER FUNCTION public.sandbox_test_definer_reopen(TEXT)
                    OWNER TO sandbox_broker_cleanup_owner;
                REVOKE ALL ON FUNCTION public.sandbox_test_definer_reopen(TEXT)
                    FROM PUBLIC;
                GRANT EXECUTE ON FUNCTION public.sandbox_test_definer_reopen(TEXT)
                    TO sandbox_test_definer_supervisor;
            """)
            original_session_user = await connection.fetchval("SELECT session_user")
            try:
                await connection.execute(
                    "SET SESSION AUTHORIZATION sandbox_test_definer_supervisor"
                )
                # Even a SECURITY DEFINER owned by the cleanup DB role
                # cannot replace the worker's immutable outcome candidate.
                with self.assertRaises(Exception) as candidate_immutable:
                    await connection.fetchval(
                        "SELECT public.sandbox_test_definer_rewrite_candidate($1)",
                        "definer-finalize-0",
                    )
                self.assertEqual(
                    getattr(candidate_immutable.exception, "sqlstate", None), "55000"
                )
                self.assertTrue(await connection.fetchval(
                    "SELECT public.sandbox_test_definer_finalize($1)",
                    "definer-finalize-0",
                ))
                # Finalization may clear the candidate, but cannot reopen a terminal job.
                with self.assertRaises(Exception) as immutable:
                    await connection.fetchval(
                        "SELECT public.sandbox_test_definer_reopen($1)",
                        "definer-finalize-0",
                    )
                self.assertEqual(
                    getattr(immutable.exception, "sqlstate", None), "P0001"
                )
                await connection.execute("RESET SESSION AUTHORIZATION")

                await connection.execute(
                    "SET SESSION AUTHORIZATION sandbox_test_definer_worker"
                )
                with self.assertRaises(Exception) as denied:
                    await connection.fetchval(
                        "SELECT public.sandbox_test_definer_finalize($1)",
                        "definer-finalize-1",
                    )
                self.assertEqual(
                    getattr(denied.exception, "sqlstate", None), "P0001"
                )
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")
                self.assertEqual(
                    await connection.fetchval("SELECT session_user"),
                    original_session_user,
                )
                await connection.execute(
                    "DROP FUNCTION IF EXISTS public.sandbox_test_definer_rewrite_candidate(TEXT)"
                )
                await connection.execute(
                    "DROP FUNCTION IF EXISTS public.sandbox_test_definer_reopen(TEXT)"
                )
                await connection.execute(
                    "DROP FUNCTION IF EXISTS public.sandbox_test_definer_finalize(TEXT)"
                )

            states = await connection.fetch(
                "SELECT job_id, state FROM public.sandbox_broker_jobs "
                "WHERE job_id = ANY($1::text[]) ORDER BY job_id",
                ["definer-finalize-0", "definer-finalize-1"],
            )
            self.assertEqual(
                [(row["job_id"], row["state"]) for row in states],
                [
                    ("definer-finalize-0", "FAIL"),
                    ("definer-finalize-1", "CLEANUP_PENDING"),
                ],
            )


    async def test_supervisor_cleanup_queue_is_read_only_scoped_and_bounded(self):
        for index in range(3):
            job_id = f"supervisor-cleanup-{index}"
            tenant_id = f"supervisor-tenant-{index}"
            await self.store.accept_request(validated_request(
                job_id=job_id,
                tenant_id=tenant_id,
                idempotency_key=f"supervisor-idem-{index}",
                request_nonce=f"supervisor-nonce-{index}",
            ))
            claim = await self.store.claim_next(
                worker_id=f"supervisor-worker-{index}", lease_seconds=60,
            )
            pending = await self.store.transition_with_lease(
                tenant_id=tenant_id,
                job_id=job_id,
                worker_id=f"supervisor-worker-{index}",
                lease_token=claim["lease_token"],
                next_state="CLEANUP_PENDING",
                expected_revision=0,
                outcome_candidate="FAIL",
            )
            self.assertEqual(pending["state"], "CLEANUP_PENDING")

        async with self.pool.acquire() as connection:
            cleanup_index = await connection.fetchval(
                "SELECT to_regclass('public.sandbox_broker_jobs_cleanup_pending_global_idx')"
            )
            self.assertEqual(
                cleanup_index,
                "sandbox_broker_jobs_cleanup_pending_global_idx",
            )
            await connection.execute("""
                DO $roles$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles
                        WHERE rolname = 'sandbox_test_supervisor_queue'
                    ) THEN
                        CREATE ROLE sandbox_test_supervisor_queue LOGIN;
                    END IF;
                END;
                $roles$;
                GRANT sandbox_broker_supervisor TO sandbox_test_supervisor_queue;
            """)
            original_session_user = await connection.fetchval("SELECT session_user")
            try:
                await connection.execute(
                    "SET SESSION AUTHORIZATION sandbox_test_supervisor_queue"
                )
                can_read_jobs = await connection.fetchval("""
                    SELECT has_table_privilege(
                        session_user, 'public.sandbox_broker_jobs', 'SELECT'
                    )
                """)
                can_write_jobs = await connection.fetchval("""
                    SELECT
                        has_table_privilege(
                            session_user, 'public.sandbox_broker_jobs', 'INSERT'
                        ) OR has_table_privilege(
                            session_user, 'public.sandbox_broker_jobs', 'UPDATE'
                        ) OR has_table_privilege(
                            session_user, 'public.sandbox_broker_jobs', 'DELETE'
                        )
                """)
                self.assertFalse(can_read_jobs)
                self.assertFalse(can_write_jobs)
                can_heartbeat = await connection.fetchval("""
                    SELECT has_function_privilege(
                        session_user,
                        'public.sandbox_broker_heartbeat_cleanup(text,text,text,bigint,integer)',
                        'EXECUTE'
                    )
                """)
                self.assertTrue(can_heartbeat)
                can_claim = await connection.fetchval("""
                    SELECT has_function_privilege(
                        session_user,
                        'public.sandbox_broker_claim_cleanup(text,text,integer)',
                        'EXECUTE'
                    )
                """)
                can_schedule_retry = await connection.fetchval("""
                    SELECT has_function_privilege(
                        session_user,
                        'public.sandbox_broker_schedule_cleanup_retry(text,text,text,bigint,timestamptz,text)',
                        'EXECUTE'
                    )
                """)
                self.assertTrue(can_claim)
                self.assertTrue(can_schedule_retry)
                # A valid call for a nonexistent job is authorized but changes nothing.
                heartbeat_noop = await connection.fetchval(
                    "SELECT public.sandbox_broker_heartbeat_cleanup($1, $2, $3, $4, $5)",
                    "missing-job", "supervisor-check", "a" * 64, 1, 60,
                )
                self.assertFalse(heartbeat_noop)
                rows = await connection.fetchval(
                    "SELECT public.sandbox_broker_list_cleanup_pending($1, $2, $3)",
                    2, None, None,
                )
                if isinstance(rows, str):
                    rows = json.loads(rows)
                self.assertEqual(len(rows), 2)
                self.assertEqual(
                    [row["job_id"] for row in rows],
                    ["supervisor-cleanup-0", "supervisor-cleanup-1"],
                )
                self.assertTrue(all(row["outcome_candidate"] == "FAIL" for row in rows))
                self.assertTrue(all("record" not in row for row in rows))
                self.assertTrue(all("resource_id" not in row for row in rows))
                next_page = await connection.fetchval(
                    "SELECT public.sandbox_broker_list_cleanup_pending($1, $2, $3)",
                    2, datetime.fromisoformat(rows[-1]["updated_at"]), rows[-1]["job_id"],
                )
                if isinstance(next_page, str):
                    next_page = json.loads(next_page)
                self.assertEqual(
                    [row["job_id"] for row in next_page],
                    ["supervisor-cleanup-2"],
                )
                final_page = await connection.fetchval(
                    "SELECT public.sandbox_broker_list_cleanup_pending($1, $2, $3)",
                    2, datetime.fromisoformat(next_page[-1]["updated_at"]), next_page[-1]["job_id"],
                )
                if isinstance(final_page, str):
                    final_page = json.loads(final_page)
                self.assertEqual(final_page, [])
                with self.assertRaises(Exception) as bad_limit:
                    await connection.fetchval(
                        "SELECT public.sandbox_broker_list_cleanup_pending($1, $2, $3)",
                        101, None, None,
                    )
                self.assertEqual(
                    getattr(bad_limit.exception, "sqlstate", None), "22023"
                )
                with self.assertRaises(Exception) as no_unbounded_default:
                    await connection.fetchval(
                        "SELECT public.sandbox_broker_list_cleanup_pending(NULL, NULL, NULL)"
                    )
                self.assertEqual(
                    getattr(no_unbounded_default.exception, "sqlstate", None),
                    "22023",
                )
                with self.assertRaises(Exception) as partial_cursor:
                    await connection.fetchval(
                        "SELECT public.sandbox_broker_list_cleanup_pending($1, $2, $3)",
                        10, None, "supervisor-cleanup-0",
                    )
                self.assertEqual(
                    getattr(partial_cursor.exception, "sqlstate", None), "22023"
                )
                with self.assertRaises(Exception) as unsafe_cursor:
                    await connection.fetchval(
                        "SELECT public.sandbox_broker_list_cleanup_pending($1, $2, $3)",
                        10, NOW, "../other-tenant",
                    )
                self.assertEqual(
                    getattr(unsafe_cursor.exception, "sqlstate", None), "22023"
                )
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")
            self.assertEqual(
                await connection.fetchval("SELECT session_user"),
                original_session_user,
            )
            remaining = await connection.fetchval(
                "SELECT count(*) FROM public.sandbox_broker_jobs "
                "WHERE state = 'CLEANUP_PENDING'"
            )
            self.assertEqual(remaining, 3)


    async def test_worker_read_procedure_rejects_malformed_job_ids(self):
        import asyncpg

        async with self.pool.acquire() as connection:
            for invalid_job_id in ("", "bad id", "../tenant-b/job", "x" * 129):
                with self.subTest(job_id=invalid_job_id):
                    with self.assertRaises(asyncpg.PostgresError) as raised:
                        await connection.fetchval(
                            "SELECT public.sandbox_broker_get_own_job($1)",
                            invalid_job_id,
                        )
                    self.assertEqual(raised.exception.sqlstate, "22023")


    async def test_api_and_worker_cannot_execute_supervisor_cleanup_queue(self):
        async with self.pool.acquire() as connection:
            await connection.execute("""
                DO $roles$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles
                        WHERE rolname = 'sandbox_test_supervisor_denied_api'
                    ) THEN
                        CREATE ROLE sandbox_test_supervisor_denied_api LOGIN;
                    END IF;
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles
                        WHERE rolname = 'sandbox_test_supervisor_denied_worker'
                    ) THEN
                        CREATE ROLE sandbox_test_supervisor_denied_worker LOGIN;
                    END IF;
                END;
                $roles$;
                GRANT sandbox_broker_api TO sandbox_test_supervisor_denied_api;
                GRANT sandbox_broker_worker TO sandbox_test_supervisor_denied_worker;
            """)
            original_session_user = await connection.fetchval("SELECT session_user")
            try:
                for login in (
                    "sandbox_test_supervisor_denied_api",
                    "sandbox_test_supervisor_denied_worker",
                ):
                    with self.subTest(login=login):
                        await connection.execute(
                            f"SET SESSION AUTHORIZATION {login}"
                        )
                        can_execute = await connection.fetchval("""
                            SELECT has_function_privilege(
                                session_user,
                                'public.sandbox_broker_list_cleanup_pending(integer,timestamptz,text)',
                                'EXECUTE'
                            )
                        """)
                        self.assertFalse(can_execute)
                        can_heartbeat = await connection.fetchval("""
                            SELECT has_function_privilege(
                                session_user,
                                'public.sandbox_broker_heartbeat_cleanup(text,text,text,bigint,integer)',
                                'EXECUTE'
                            )
                        """)
                        self.assertFalse(can_heartbeat)
                        can_claim = await connection.fetchval("""
                            SELECT has_function_privilege(
                                session_user,
                                'public.sandbox_broker_claim_cleanup(text,text,integer)',
                                'EXECUTE'
                            )
                        """)
                        can_schedule_retry = await connection.fetchval("""
                            SELECT has_function_privilege(
                                session_user,
                                'public.sandbox_broker_schedule_cleanup_retry(text,text,text,bigint,timestamptz,text)',
                                'EXECUTE'
                            )
                        """)
                        self.assertFalse(can_claim)
                        self.assertFalse(can_schedule_retry)
                        with self.assertRaises(Exception) as denied_claim:
                            await connection.fetchval(
                                "SELECT public.sandbox_broker_claim_cleanup($1, $2, $3)",
                                "denied-supervisor", "a" * 64, 60,
                            )
                        self.assertEqual(
                            getattr(denied_claim.exception, "sqlstate", None),
                            "42501",
                        )
                        with self.assertRaises(Exception) as denied_retry:
                            await connection.fetchval(
                                "SELECT public.sandbox_broker_schedule_cleanup_retry($1, $2, $3, $4, $5, $6)",
                                "missing-job", "denied-supervisor", "a" * 64, 1,
                                datetime.now(timezone.utc) + timedelta(seconds=30),
                                "TEST_RETRY",
                            )
                        self.assertEqual(
                            getattr(denied_retry.exception, "sqlstate", None),
                            "42501",
                        )
                        with self.assertRaises(Exception) as denied:
                            await connection.fetchval(
                                "SELECT public.sandbox_broker_list_cleanup_pending($1, $2, $3)",
                                10, None, None,
                            )
                        self.assertEqual(
                            getattr(denied.exception, "sqlstate", None),
                            "42501",
                        )
                        with self.assertRaises(Exception) as heartbeat_denied:
                            await connection.fetchval(
                                "SELECT public.sandbox_broker_heartbeat_cleanup($1, $2, $3, $4, $5)",
                                "missing-job", "denied-supervisor", "a" * 64, 1, 60,
                            )
                        self.assertEqual(
                            getattr(heartbeat_denied.exception, "sqlstate", None),
                            "42501",
                        )
                        await connection.execute("RESET SESSION AUTHORIZATION")
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")
            self.assertEqual(
                await connection.fetchval("SELECT session_user"),
                original_session_user,
            )


    async def test_supervisor_cleanup_claim_is_atomic_and_expired_lease_is_reclaimable(self):
        await self.store.accept_request(validated_request())
        worker_claim = await self.store.claim_next(
            worker_id="cleanup-worker", lease_seconds=60,
        )
        revision = 0
        for state in ("VALIDATING", "STARTING", "RUNNING", "COLLECTING"):
            await self.store.transition_with_lease(
                tenant_id="integration-tenant",
                job_id="integration-job-1",
                worker_id="cleanup-worker",
                lease_token=worker_claim["lease_token"],
                next_state=state,
                expected_revision=revision,
            )
            revision += 1
        await self.store.transition_with_lease(
            tenant_id="integration-tenant",
            job_id="integration-job-1",
            worker_id="cleanup-worker",
            lease_token=worker_claim["lease_token"],
            next_state="CLEANUP_PENDING",
            expected_revision=revision,
            outcome_candidate="FAIL",
        )

        async def claim(supervisor_id, token_hash):
            async with self.pool.acquire() as connection:
                return await connection.fetchval(
                    "SELECT public.sandbox_broker_claim_cleanup($1, $2, $3)",
                    supervisor_id, token_hash, 60,
                )

        hashes = [
            hashlib.sha256(b"supervisor-claim-a").hexdigest(),
            hashlib.sha256(b"supervisor-claim-b").hexdigest(),
        ]
        first, second = await asyncio.gather(
            claim("supervisor-a", hashes[0]),
            claim("supervisor-b", hashes[1]),
        )
        winners = [item for item in (first, second) if item is not None]
        self.assertEqual(len(winners), 1)
        winner = winners[0]
        if isinstance(winner, str):
            winner = json.loads(winner)
        self.assertEqual(winner["cleanup_attempt_count"], 1)
        self.assertEqual(winner["cleanup_revision"], 1)

        async with self.pool.acquire() as connection:
            await connection.execute(
                "UPDATE public.sandbox_broker_jobs "
                "SET cleanup_lease_expires_at = now() - interval '1 second' "
                "WHERE job_id = $1",
                "integration-job-1",
            )
        reclaimed_hash = hashlib.sha256(
            b"supervisor-claim-reclaimed"
        ).hexdigest()
        reclaimed = await claim("supervisor-reclaimed", reclaimed_hash)
        self.assertIsNotNone(reclaimed)
        if isinstance(reclaimed, str):
            reclaimed = json.loads(reclaimed)
        self.assertEqual(reclaimed["cleanup_attempt_count"], 2)
        self.assertEqual(reclaimed["cleanup_revision"], 2)

        async with self.pool.acquire() as connection:
            # A retry timestamp that was in the future at transaction start
            # must be rejected if it has expired before the procedure runs.
            async with connection.transaction():
                stale_retry_at = await connection.fetchval(
                    "SELECT transaction_timestamp() + interval '1 second'"
                )
                await asyncio.sleep(1.25)
                with self.assertRaises(Exception) as rejected:
                    async with connection.transaction():
                        await connection.fetchval(
                            "SELECT public.sandbox_broker_schedule_cleanup_retry("
                            "$1, $2, $3, $4, $5, $6)",
                            "integration-job-1",
                            "supervisor-reclaimed",
                            reclaimed_hash,
                            reclaimed["cleanup_revision"],
                            stale_retry_at,
                            "PROVIDER_TIMEOUT",
                        )
                self.assertEqual(
                    getattr(rejected.exception, "sqlstate", None), "22023"
                )

            scheduled = await connection.fetchval(
                "SELECT public.sandbox_broker_schedule_cleanup_retry("
                "$1, $2, $3, $4, now() + interval '60 seconds', $5)",
                "integration-job-1",
                "supervisor-reclaimed",
                reclaimed_hash,
                reclaimed["cleanup_revision"],
                "PROVIDER_TIMEOUT",
            )
            self.assertTrue(scheduled)

            # A replay with the consumed lease/revision must not mutate state.
            replayed = await connection.fetchval(
                "SELECT public.sandbox_broker_schedule_cleanup_retry("
                "$1, $2, $3, $4, now() + interval '60 seconds', $5)",
                "integration-job-1",
                "supervisor-reclaimed",
                reclaimed_hash,
                reclaimed["cleanup_revision"],
                "PROVIDER_TIMEOUT",
            )
            self.assertFalse(replayed)

        # The scheduled retry is not eligible before its persisted due time.
        self.assertIsNone(
            await claim(
                "supervisor-too-early",
                hashlib.sha256(b"supervisor-claim-early").hexdigest(),
            )
        )
        async with self.pool.acquire() as connection:
            await connection.execute(
                "UPDATE public.sandbox_broker_jobs "
                "SET cleanup_next_attempt_at = now() - interval '1 second' "
                "WHERE job_id = $1",
                "integration-job-1",
            )
        after_retry_hash = hashlib.sha256(b"supervisor-claim-after-retry").hexdigest()
        after_retry = await claim("supervisor-after-retry", after_retry_hash)
        self.assertIsNotNone(after_retry)
        if isinstance(after_retry, str):
            after_retry = json.loads(after_retry)
        self.assertEqual(after_retry["cleanup_attempt_count"], 3)
        self.assertEqual(after_retry["cleanup_revision"], 4)

        # Raise the cap before claiming attempt four; otherwise the broker
        # correctly refuses the claim before the clock regression is exercised.
        async with self.pool.acquire() as connection:
            await connection.execute(
                "UPDATE public.sandbox_broker_jobs "
                "SET cleanup_attempt_limit = 4 WHERE job_id = $1",
                "integration-job-1",
            )

        # A long-lived transaction must evaluate retry eligibility using the
        # actual clock, not the transaction-start timestamp returned by now().
        clock_claim_hash = hashlib.sha256(b"supervisor-claim-clock").hexdigest()
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                await connection.execute(
                    "UPDATE public.sandbox_broker_jobs "
                    "SET cleanup_lease_owner = NULL, cleanup_lease_token_hash = NULL, "
                    "cleanup_lease_expires_at = NULL, cleanup_lease_deadline_at = NULL, "
                    "cleanup_next_attempt_at = clock_timestamp() + interval '1 second' "
                    "WHERE job_id = $1",
                    "integration-job-1",
                )
                await asyncio.sleep(1.25)
                clock_claim_raw = await connection.fetchval(
                    "SELECT public.sandbox_broker_claim_cleanup($1, $2, $3)",
                    "supervisor-clock-check", clock_claim_hash, 60,
                )
                clock_claim = (
                    json.loads(clock_claim_raw)
                    if isinstance(clock_claim_raw, str) else clock_claim_raw
                )
                self.assertIsNotNone(clock_claim)
                self.assertEqual(clock_claim["cleanup_attempt_count"], 4)
                self.assertEqual(clock_claim["cleanup_revision"], 5)

        # The final permitted attempt is quarantined after its failed retry.
        async with self.pool.acquire() as connection:
            quarantined = await connection.fetchval(
                "SELECT public.sandbox_broker_schedule_cleanup_retry("
                "$1, $2, $3, $4, now() + interval '60 seconds', $5)",
                "integration-job-1",
                "supervisor-clock-check",
                clock_claim_hash,
                clock_claim["cleanup_revision"],
                "PROVIDER_TIMEOUT",
            )
            self.assertTrue(quarantined)
            review_state = await connection.fetchrow(
                "SELECT state, cleanup_manual_review_required, "
                "cleanup_attempt_count, cleanup_attempt_limit "
                "FROM public.sandbox_broker_jobs WHERE job_id = $1",
                "integration-job-1",
            )
            self.assertEqual(review_state["state"], "CLEANUP_PENDING")
            self.assertTrue(review_state["cleanup_manual_review_required"])
            self.assertEqual(review_state["cleanup_attempt_count"], 4)
            self.assertEqual(review_state["cleanup_attempt_limit"], 4)
            active_count = await connection.fetchval(
                "SELECT count(*) FROM public.sandbox_broker_jobs "
                "WHERE tenant_id = $1 AND state IN "
                "('QUEUED', 'VALIDATING', 'STARTING', 'RUNNING', "
                "'COLLECTING', 'CLEANUP_PENDING')",
                "integration-tenant",
            )
            self.assertEqual(active_count, 1)

        # Exhausted work is not automatically retried and remains quarantined.
        self.assertIsNone(
            await claim(
                "supervisor-after-exhaustion",
                hashlib.sha256(b"supervisor-claim-exhausted").hexdigest(),
            )
        )


    async def test_crashed_final_cleanup_attempt_is_quarantined_after_lease_expiry(self):
        await self.store.accept_request(validated_request(
            job_id="integration-crash-job",
            tenant_id="integration-crash-tenant",
            idempotency_key="integration-crash-idem",
            request_nonce="integration-crash-nonce",
        ))
        worker_claim = await self.store.claim_next(
            worker_id="cleanup-crash-worker", lease_seconds=60,
        )
        revision = 0
        for state in ("VALIDATING", "STARTING", "RUNNING", "COLLECTING"):
            await self.store.transition_with_lease(
                tenant_id="integration-crash-tenant",
                job_id="integration-crash-job",
                worker_id="cleanup-crash-worker",
                lease_token=worker_claim["lease_token"],
                next_state=state,
                expected_revision=revision,
            )
            revision += 1
        await self.store.transition_with_lease(
            tenant_id="integration-crash-tenant",
            job_id="integration-crash-job",
            worker_id="cleanup-crash-worker",
            lease_token=worker_claim["lease_token"],
            next_state="CLEANUP_PENDING",
            expected_revision=revision,
            outcome_candidate="FAIL",
        )

        async with self.pool.acquire() as connection:
            await connection.execute(
                "UPDATE public.sandbox_broker_jobs "
                "SET cleanup_attempt_limit = 1 WHERE job_id = $1",
                "integration-crash-job",
            )
            final_claim_raw = await connection.fetchval(
                "SELECT public.sandbox_broker_claim_cleanup($1, $2, $3)",
                "supervisor-crash-test",
                hashlib.sha256(b"final-attempt-crash-token").hexdigest(),
                60,
            )
        final_claim = (
            json.loads(final_claim_raw)
            if isinstance(final_claim_raw, str) else final_claim_raw
        )
        self.assertEqual(final_claim["cleanup_attempt_count"], 1)

        async with self.pool.acquire() as connection:
            await connection.execute(
                "UPDATE public.sandbox_broker_jobs "
                "SET cleanup_lease_expires_at = now() - interval '1 second' "
                "WHERE job_id = $1",
                "integration-crash-job",
            )
            # The next claim call performs the expired-final-attempt quarantine.
            next_claim = await connection.fetchval(
                "SELECT public.sandbox_broker_claim_cleanup($1, $2, $3)",
                "supervisor-after-crash",
                hashlib.sha256(b"post-crash-token").hexdigest(),
                60,
            )
            self.assertIsNone(next_claim)
            state = await connection.fetchrow(
                "SELECT state, cleanup_manual_review_required, "
                "cleanup_last_error_code, cleanup_lease_owner "
                "FROM public.sandbox_broker_jobs WHERE job_id = $1",
                "integration-crash-job",
            )
        self.assertEqual(state["state"], "CLEANUP_PENDING")
        self.assertTrue(state["cleanup_manual_review_required"])
        self.assertEqual(state["cleanup_last_error_code"], "ATTEMPTS_EXHAUSTED")
        self.assertIsNone(state["cleanup_lease_owner"])

    async def test_cleanup_heartbeat_is_token_fenced_and_capped_by_attempt_deadline(self):
        await self.store.accept_request(validated_request(
            job_id="integration-heartbeat-job",
            tenant_id="integration-heartbeat-tenant",
            idempotency_key="integration-heartbeat-idem",
            request_nonce="integration-heartbeat-nonce",
        ))
        worker_claim = await self.store.claim_next(
            worker_id="cleanup-heartbeat-worker", lease_seconds=60,
        )
        revision = 0
        for state in ("VALIDATING", "STARTING", "RUNNING", "COLLECTING"):
            await self.store.transition_with_lease(
                tenant_id="integration-heartbeat-tenant",
                job_id="integration-heartbeat-job",
                worker_id="cleanup-heartbeat-worker",
                lease_token=worker_claim["lease_token"],
                next_state=state,
                expected_revision=revision,
            )
            revision += 1
        await self.store.transition_with_lease(
            tenant_id="integration-heartbeat-tenant",
            job_id="integration-heartbeat-job",
            worker_id="cleanup-heartbeat-worker",
            lease_token=worker_claim["lease_token"],
            next_state="CLEANUP_PENDING",
            expected_revision=revision,
            outcome_candidate="FAIL",
        )
        supervisor_id = "supervisor-heartbeat-test"
        token_hash = hashlib.sha256(b"heartbeat-token").hexdigest()
        async with self.pool.acquire() as connection:
            raw = await connection.fetchval(
                "SELECT public.sandbox_broker_claim_cleanup($1, $2, $3)",
                supervisor_id, token_hash, 60,
            )
            claim = json.loads(raw) if isinstance(raw, str) else raw
            original_expiry = datetime.fromisoformat(
                claim["cleanup_lease_expires_at"].replace("Z", "+00:00")
            )
            extended = await connection.fetchval(
                "SELECT public.sandbox_broker_heartbeat_cleanup($1, $2, $3, $4, $5)",
                "integration-heartbeat-job", supervisor_id, token_hash,
                claim["cleanup_revision"], 120,
            )
            self.assertTrue(extended)
            stale = await connection.fetchval(
                "SELECT public.sandbox_broker_heartbeat_cleanup($1, $2, $3, $4, $5)",
                "integration-heartbeat-job", supervisor_id,
                hashlib.sha256(b"wrong-token").hexdigest(),
                claim["cleanup_revision"], 120,
            )
            self.assertFalse(stale)
            row = await connection.fetchrow(
                "SELECT cleanup_lease_expires_at, cleanup_lease_deadline_at "
                "FROM public.sandbox_broker_jobs WHERE job_id = $1",
                "integration-heartbeat-job",
            )
            self.assertGreater(row["cleanup_lease_expires_at"], original_expiry)
            self.assertLessEqual(
                row["cleanup_lease_expires_at"], row["cleanup_lease_deadline_at"]
            )

            # A shorter heartbeat request must never shorten an existing lease.
            expiry_before_short_heartbeat = row["cleanup_lease_expires_at"]
            shorter_heartbeat = await connection.fetchval(
                "SELECT public.sandbox_broker_heartbeat_cleanup($1, $2, $3, $4, $5)",
                "integration-heartbeat-job", supervisor_id, token_hash,
                claim["cleanup_revision"], 10,
            )
            self.assertTrue(shorter_heartbeat)
            row = await connection.fetchrow(
                "SELECT cleanup_lease_expires_at, cleanup_lease_deadline_at "
                "FROM public.sandbox_broker_jobs WHERE job_id = $1",
                "integration-heartbeat-job",
            )
            self.assertGreaterEqual(
                row["cleanup_lease_expires_at"], expiry_before_short_heartbeat
            )

            # Even a valid owner cannot extend beyond the fixed 10-minute cap.
            await connection.execute(
                "UPDATE public.sandbox_broker_jobs "
                "SET cleanup_lease_expires_at = now() + interval '4 seconds', "
                "cleanup_lease_deadline_at = now() + interval '5 seconds' "
                "WHERE job_id = $1",
                "integration-heartbeat-job",
            )
            capped = await connection.fetchval(
                "SELECT public.sandbox_broker_heartbeat_cleanup($1, $2, $3, $4, $5)",
                "integration-heartbeat-job", supervisor_id, token_hash,
                claim["cleanup_revision"], 300,
            )
            self.assertTrue(capped)
            row = await connection.fetchrow(
                "SELECT cleanup_lease_expires_at, cleanup_lease_deadline_at "
                "FROM public.sandbox_broker_jobs WHERE job_id = $1",
                "integration-heartbeat-job",
            )
            self.assertLessEqual(
                row["cleanup_lease_expires_at"], row["cleanup_lease_deadline_at"]
            )

            # An expired lease cannot be revived by a delayed heartbeat.
            await connection.execute(
                "UPDATE public.sandbox_broker_jobs "
                "SET cleanup_lease_expires_at = now() - interval '1 second' "
                "WHERE job_id = $1",
                "integration-heartbeat-job",
            )
            expired = await connection.fetchval(
                "SELECT public.sandbox_broker_heartbeat_cleanup($1, $2, $3, $4, $5)",
                "integration-heartbeat-job", supervisor_id, token_hash,
                claim["cleanup_revision"], 120,
            )
            self.assertFalse(expired)

        # Keep one transaction open across the lease expiry. PostgreSQL now()
        # remains fixed at transaction start, while clock_timestamp() advances.
        # A heartbeat issued after expiry must therefore fail even in this
        # long-lived transaction; this deterministically catches stale now().
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                await connection.execute(
                    "UPDATE public.sandbox_broker_jobs "
                    "SET cleanup_lease_expires_at = clock_timestamp() + interval '1 second', "
                    "cleanup_lease_deadline_at = clock_timestamp() + interval '5 minutes' "
                    "WHERE job_id = $1",
                    "integration-heartbeat-job",
                )
                await asyncio.sleep(1.25)
                delayed_result = await connection.fetchval(
                    "SELECT public.sandbox_broker_heartbeat_cleanup($1, $2, $3, $4, $5)",
                    "integration-heartbeat-job", supervisor_id, token_hash,
                    claim["cleanup_revision"], 120,
                )
                self.assertFalse(delayed_result)


    async def test_provisioner_respects_cancellation_and_reconciles_inflight_create(self):
        async def make_starting(job_id, tenant_id, idem, nonce):
            await self.store.accept_request(validated_request(
                job_id=job_id, tenant_id=tenant_id,
                idempotency_key=idem, request_nonce=nonce,
            ))
            worker_claim = await self.store.claim_next(
                worker_id=f"worker-{job_id}", lease_seconds=60,
            )
            self.assertIsNotNone(worker_claim)
            await self.store.transition_with_lease(
                tenant_id=tenant_id, job_id=job_id,
                worker_id=f"worker-{job_id}",
                lease_token=worker_claim["lease_token"],
                next_state="VALIDATING", expected_revision=0,
            )
            await self.store.transition_with_lease(
                tenant_id=tenant_id, job_id=job_id,
                worker_id=f"worker-{job_id}",
                lease_token=worker_claim["lease_token"],
                next_state="STARTING", expected_revision=1,
            )

        jobs = [
            ("cancel-before-claim", "cancel-tenant-a"),
            ("cancel-before-create", "cancel-tenant-b"),
            ("cancel-during-create", "cancel-tenant-c"),
            ("cancel-before-retry", "cancel-tenant-d"),
        ]
        for index, (job_id, tenant_id) in enumerate(jobs, start=1):
            await make_starting(
                job_id, tenant_id, f"cancel-idem-{index}", f"cancel-nonce-{index}",
            )

        async with self.pool.acquire() as connection:
            await connection.execute("""
                DO $roles$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles
                        WHERE rolname = 'sandbox_test_provision_cancel'
                    ) THEN
                        CREATE ROLE sandbox_test_provision_cancel LOGIN;
                    END IF;
                END;
                $roles$;
                GRANT sandbox_broker_provisioner TO sandbox_test_provision_cancel;
            """)

            await connection.execute(
                "SET SESSION AUTHORIZATION sandbox_test_provision_cancel"
            )
            try:
                async def record_intent(job_id, tenant_id, suffix):
                    return await connection.fetchval("""
                        SELECT public.sandbox_broker_record_provisioning_intent(
                            $1, $2, $3, $4, $5, $6, $7
                        )
                    """, f"intent-{suffix}", job_id, "provider-cancel",
                         "account-cancel", f"provider-key-{suffix}",
                         "discord-small-v1", "policy-cancel")

                async def claim(suffix):
                    token_hash = hashlib.sha256(
                        f"cancel-token-{suffix}".encode()
                    ).hexdigest()
                    value = await connection.fetchval("""
                        SELECT public.sandbox_broker_claim_provisioning_intent($1, $2, $3)
                    """, "provisioner-cancel-owner", token_hash, 60)
                    if isinstance(value, str):
                        value = json.loads(value)
                    return token_hash, value

                # A cancellation before the first claim must keep an
                # INTENT_RECORDED job out of the provisioning queue.
                await record_intent("cancel-before-claim", "cancel-tenant-a", "a")
                await connection.execute("RESET SESSION AUTHORIZATION")
                await connection.execute("""
                    UPDATE public.sandbox_broker_jobs
                    SET cancel_requested = TRUE,
                        cancel_requested_at = clock_timestamp(),
                        cancellation_deadline_at = clock_timestamp() + interval '300 seconds'
                    WHERE job_id = 'cancel-before-claim'
                """)
                await connection.execute(
                    "SET SESSION AUTHORIZATION sandbox_test_provision_cancel"
                )
                token_a, skipped = await claim("a")
                self.assertIsNone(skipped)

                # If cancellation arrives after claim but before the external
                # create request is marked, the fenced transition must reject it.
                await record_intent("cancel-before-create", "cancel-tenant-b", "b")
                token_b, claimed_b = await claim("b")
                self.assertEqual(claimed_b["lifecycle_state"], "INTENT_RECORDED")
                await connection.execute("RESET SESSION AUTHORIZATION")
                await connection.execute("""
                    UPDATE public.sandbox_broker_jobs
                    SET cancel_requested = TRUE,
                        cancel_requested_at = clock_timestamp(),
                        cancellation_deadline_at = clock_timestamp() + interval '300 seconds'
                    WHERE job_id = 'cancel-before-create'
                """)
                await connection.execute(
                    "SET SESSION AUTHORIZATION sandbox_test_provision_cancel"
                )
                with self.assertRaises(Exception) as cancelled_create:
                    await connection.fetchval("""
                        SELECT public.sandbox_broker_mark_create_requested(
                            $1, $2, $3, $4, $5
                        )
                    """, "cancel-before-create", "intent-b",
                         "provisioner-cancel-owner", token_b, claimed_b["revision"])
                self.assertEqual(
                    getattr(cancelled_create.exception, "sqlstate", None), "22023"
                )

                # Once CREATE_REQUESTED exists, cancellation must not discard
                # the in-flight outcome: reclaim it as reconciliation-only,
                # then allow resource registration so cleanup can find it.
                await record_intent("cancel-during-create", "cancel-tenant-c", "c")
                token_c1, claimed_c1 = await claim("c1")
                next_revision = await connection.fetchval("""
                    SELECT public.sandbox_broker_mark_create_requested($1, $2, $3, $4, $5)
                """, "cancel-during-create", "intent-c", "provisioner-cancel-owner",
                     token_c1, claimed_c1["revision"])
                await connection.execute("RESET SESSION AUTHORIZATION")
                await connection.execute("""
                    UPDATE public.sandbox_broker_jobs
                    SET cancel_requested = TRUE,
                        cancel_requested_at = clock_timestamp(),
                        cancellation_deadline_at = clock_timestamp() + interval '300 seconds'
                    WHERE job_id = 'cancel-during-create'
                """)
                await connection.execute("""
                    UPDATE public.sandbox_broker_provisioning_intents
                    SET lease_expires_at = clock_timestamp() - interval '1 second',
                        next_attempt_at = clock_timestamp() - interval '1 second'
                    WHERE job_id = 'cancel-during-create'
                """)
                await connection.execute(
                    "SET SESSION AUTHORIZATION sandbox_test_provision_cancel"
                )
                token_c2, claimed_c2 = await claim("c2")
                self.assertEqual(claimed_c2["lifecycle_state"], "CREATE_REQUESTED")
                self.assertTrue(claimed_c2["reconciliation_required"])
                self.assertTrue(claimed_c2["cancel_requested"])
                registered = await connection.fetchval("""
                    SELECT public.sandbox_broker_register_resource(
                        $1, $2, $3, $4, $5, $6, $7, $8, $9
                    )
                """, "resource-cancel-c", "cancel-during-create",
                     "provider-cancel", "account-cancel", "provider-resource-c",
                     "provider-key-c", "provisioner-cancel-owner", token_c2,
                     claimed_c2["revision"])
                self.assertEqual(registered, "resource-cancel-c")

                # A retry requested after cancellation is quarantined for
                # manual review rather than re-entering the automatic queue.
                await record_intent("cancel-before-retry", "cancel-tenant-d", "d")
                token_d, claimed_d = await claim("d")
                revision_d = await connection.fetchval("""
                    SELECT public.sandbox_broker_mark_create_requested($1, $2, $3, $4, $5)
                """, "cancel-before-retry", "intent-d", "provisioner-cancel-owner",
                     token_d, claimed_d["revision"])
                await connection.execute("RESET SESSION AUTHORIZATION")
                await connection.execute("""
                    UPDATE public.sandbox_broker_jobs
                    SET cancel_requested = TRUE,
                        cancel_requested_at = clock_timestamp(),
                        cancellation_deadline_at = clock_timestamp() + interval '300 seconds'
                    WHERE job_id = 'cancel-before-retry'
                """)
                await connection.execute(
                    "SET SESSION AUTHORIZATION sandbox_test_provision_cancel"
                )
                scheduled = await connection.fetchval("""
                    SELECT public.sandbox_broker_schedule_provisioning_retry(
                        $1, $2, $3, $4, $5, $6, $7
                    )
                """, "cancel-before-retry", "provisioner-cancel-owner", token_d,
                     revision_d, 60, "CANCEL_REQUESTED", False)
                if isinstance(scheduled, str):
                    scheduled = json.loads(scheduled)
                self.assertTrue(scheduled["manual_review_required"])
                self.assertEqual(scheduled["lifecycle_state"], "CREATE_REQUESTED")
                next_token = hashlib.sha256(b"cancel-token-d-next").hexdigest()
                next_claim = await connection.fetchval("""
                    SELECT public.sandbox_broker_claim_provisioning_intent($1, $2, $3)
                """, "provisioner-cancel-owner", next_token, 60)
                self.assertIsNone(next_claim)
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")

    

    async def test_provisioner_intent_read_returns_live_cancellation_snapshot(self):
        job_id = "live-cancel-read-job"
        tenant_id = "live-cancel-read-tenant"
        await self.store.accept_request(validated_request(
            job_id=job_id, tenant_id=tenant_id,
            idempotency_key="live-cancel-read-admission",
            request_nonce="live-cancel-read-nonce",
        ))
        worker_claim = await self.store.claim_next(
            worker_id="live-cancel-read-worker", lease_seconds=60,
        )
        self.assertIsNotNone(worker_claim)
        await self.store.transition_with_lease(
            tenant_id=tenant_id, job_id=job_id,
            worker_id="live-cancel-read-worker",
            lease_token=worker_claim["lease_token"],
            next_state="VALIDATING", expected_revision=0,
        )
        await self.store.transition_with_lease(
            tenant_id=tenant_id, job_id=job_id,
            worker_id="live-cancel-read-worker",
            lease_token=worker_claim["lease_token"],
            next_state="STARTING", expected_revision=1,
        )

        async with self.pool.acquire() as connection:
            await connection.execute("""
                DO $roles$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles
                        WHERE rolname = 'sandbox_test_live_cancel_provisioner'
                    ) THEN
                        CREATE ROLE sandbox_test_live_cancel_provisioner LOGIN;
                    END IF;
                END;
                $roles$;
                GRANT sandbox_broker_provisioner
                    TO sandbox_test_live_cancel_provisioner;
            """)
            await connection.execute(
                "SET SESSION AUTHORIZATION sandbox_test_live_cancel_provisioner"
            )
            try:
                await connection.fetchval("""
                    SELECT public.sandbox_broker_record_provisioning_intent(
                        $1, $2, $3, $4, $5, $6, $7
                    )
                """, "live-cancel-read-intent", job_id, "provider-live",
                     "account-live", "live-cancel-read-key",
                     "discord-small-v1", "policy-live")
                before = await connection.fetchval("""
                    SELECT public.sandbox_broker_get_provisioning_intent($1)
                """, job_id)
                before = json.loads(before) if isinstance(before, str) else before
                self.assertIs(before["cancel_requested"], False)
                self.assertEqual(before["job_state"], "STARTING")
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")

            await connection.execute("""
                UPDATE public.sandbox_broker_jobs
                SET cancel_requested = TRUE,
                    cancel_requested_at = clock_timestamp(),
                    cancellation_deadline_at = clock_timestamp() + interval '300 seconds'
                WHERE job_id = $1
            """, job_id)

            await connection.execute(
                "SET SESSION AUTHORIZATION sandbox_test_live_cancel_provisioner"
            )
            try:
                after = await connection.fetchval("""
                    SELECT public.sandbox_broker_get_provisioning_intent($1)
                """, job_id)
                after = json.loads(after) if isinstance(after, str) else after
                self.assertIs(after["cancel_requested"], True)
                self.assertEqual(after["job_state"], "STARTING")
                self.assertEqual(after["intent_key"], "live-cancel-read-intent")
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")

            # The worker and API roles cannot use this Provisioner-only read.
            for role in ("sandbox_broker_api", "sandbox_broker_worker",
                         "sandbox_broker_supervisor"):
                allowed = await connection.fetchval("""
                    SELECT has_function_privilege(
                        $1,
                        'public.sandbox_broker_get_provisioning_intent(text)',
                        'EXECUTE'
                    )
                """, role)
                self.assertFalse(allowed, role)


    async def test_api_worker_and_provisioner_cannot_execute_supervisor_resource_evidence(self):
        logins = (
            ("sandbox_test_evidence_denied_api", "sandbox_broker_api"),
            ("sandbox_test_evidence_denied_worker", "sandbox_broker_worker"),
            ("sandbox_test_evidence_denied_provisioner", "sandbox_broker_provisioner"),
        )
        async with self.pool.acquire() as connection:
            await connection.execute("""
                DO $roles$
                BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sandbox_test_evidence_denied_api') THEN
                        CREATE ROLE sandbox_test_evidence_denied_api LOGIN;
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sandbox_test_evidence_denied_worker') THEN
                        CREATE ROLE sandbox_test_evidence_denied_worker LOGIN;
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sandbox_test_evidence_denied_provisioner') THEN
                        CREATE ROLE sandbox_test_evidence_denied_provisioner LOGIN;
                    END IF;
                END;
                $roles$;
                GRANT sandbox_broker_api TO sandbox_test_evidence_denied_api;
                GRANT sandbox_broker_worker TO sandbox_test_evidence_denied_worker;
                GRANT sandbox_broker_provisioner TO sandbox_test_evidence_denied_provisioner;
            """)
            original_session_user = await connection.fetchval("SELECT session_user")
            protected_functions = (
                ("public.sandbox_broker_list_cleanup_pending(integer,timestamptz,text)", "cleanup_list"),
                ("public.sandbox_broker_claim_cleanup(text,text,integer)", "cleanup_claim"),
                ("public.sandbox_broker_heartbeat_cleanup(text,text,text,bigint,integer)", "cleanup_heartbeat"),
                ("public.sandbox_broker_schedule_cleanup_retry(text,text,text,bigint,timestamptz,text)", "cleanup_retry"),
                ("public.sandbox_broker_record_provider_observation(text,text,text,text,text,text,timestamptz,boolean,text,text,text,text,text,text,bigint)", "observation"),
                ("public.sandbox_broker_get_cleanup_resource(text,text,text,bigint)", "resource_read"),
                ("public.sandbox_broker_request_resource_termination(text,text,bigint,text,text,bigint)", "termination"),
            )
            try:
                for login, _service_role in logins:
                    await connection.execute(f"SET SESSION AUTHORIZATION {login}")
                    try:
                        for signature, operation in protected_functions:
                            allowed = await connection.fetchval(
                                "SELECT has_function_privilege(session_user, $1, 'EXECUTE')",
                                signature,
                            )
                            self.assertFalse(allowed, f"{login} unexpectedly has EXECUTE on {signature}")

                            with self.assertRaises(Exception) as denied:
                                if operation == "cleanup_list":
                                    await connection.fetchval(
                                        "SELECT public.sandbox_broker_list_cleanup_pending($1, $2, $3)",
                                        10, None, None,
                                    )
                                elif operation == "cleanup_claim":
                                    await connection.fetchval(
                                        "SELECT public.sandbox_broker_claim_cleanup($1, $2, $3)",
                                        "denied-supervisor", "b" * 64, 60,
                                    )
                                elif operation == "cleanup_heartbeat":
                                    await connection.fetchval(
                                        "SELECT public.sandbox_broker_heartbeat_cleanup($1, $2, $3, $4, $5)",
                                        "denied-job", "denied-supervisor", "b" * 64, 1, 60,
                                    )
                                elif operation == "cleanup_retry":
                                    await connection.fetchval(
                                        "SELECT public.sandbox_broker_schedule_cleanup_retry($1, $2, $3, $4, $5, $6)",
                                        "denied-job", "denied-supervisor", "b" * 64, 1,
                                        NOW + timedelta(seconds=30), "TEST_RETRY",
                                    )
                                elif operation == "observation":
                                    await connection.fetchval("""
                                        SELECT public.sandbox_broker_record_provider_observation(
                                            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10,
                                            $11, $12, $13, $14, $15
                                        )
                                    """, "denied-resource", "denied-job", "provider-test",
                                         "account-test", "resource-test", "TERMINATED",
                                         NOW, True, "request-ref", "a" * 64,
                                         "adapter-v1", "policy-v1", "denied-supervisor",
                                         "b" * 64, 1)
                                elif operation == "resource_read":
                                    await connection.fetchval("""
                                        SELECT public.sandbox_broker_get_cleanup_resource($1, $2, $3, $4)
                                    """, "denied-job", "denied-supervisor", "b" * 64, 1)
                                else:
                                    await connection.fetchval("""
                                        SELECT public.sandbox_broker_request_resource_termination(
                                            $1, $2, $3, $4, $5, $6
                                        )
                                    """, "denied-job", "denied-resource", 0,
                                         "denied-supervisor", "b" * 64, 1)
                            self.assertEqual(
                                getattr(denied.exception, "sqlstate", None),
                                "42501",
                                f"{login} did not receive privilege denial for {signature}",
                            )
                    finally:
                        await connection.execute("RESET SESSION AUTHORIZATION")
            finally:
                await connection.execute("RESET SESSION AUTHORIZATION")
            self.assertEqual(await connection.fetchval("SELECT session_user"), original_session_user)


if __name__ == "__main__":
    unittest.main()
