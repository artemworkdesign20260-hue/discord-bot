import copy
import json
import unittest
from datetime import datetime, timezone

from sandbox_broker_postgres import (
    BrokerIdempotencyConflict,
    BrokerJobNotFound,
    BrokerLeaseLost,
    BrokerPersistenceError,
    BrokerQuotaExceeded,
    BrokerReplayError,
    PostgresBrokerStore,
)
from sandbox_broker_protocol import validate_job_request


NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def validated_request(**overrides):
    request = {
        "schema_version": 1,
        "job_id": "job-store-1",
        "tenant_id": "tenant-1",
        "idempotency_key": "idem-store-1",
        "request_nonce": "nonce-store-1",
        "issued_at": "2026-12-20T11:59:30Z",
        "expires_at": "2026-12-20T12:01:30Z",
        "project_digest": "a" * 64,
        "criteria_digest": "b" * 64,
        "harness_version": "harness-1",
        "harness_digest": "c" * 64,
        "dsl_version": "1",
        "resource_profile_version": "discord-small-v1",
        "bundle_size_bytes": 1024,
    }
    request.update(overrides)
    raw = json.dumps(request)
    return validate_job_request(raw, now=NOW)


class FakeUniqueViolation(Exception):
    sqlstate = "23505"


class FakeTransaction:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        self.snapshot = copy.deepcopy(self.connection.rows)
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self.connection.rows = self.snapshot
        return False


class FakeConnection:
    def __init__(self):
        self.rows = {}

    def transaction(self):
        return FakeTransaction(self)

    async def fetchrow(self, query, *args):
        if query.lstrip().startswith("INSERT INTO sandbox_broker_jobs"):
            job_id, tenant, idem, nonce, fingerprint, encoded = args
            if any(row["tenant_id"] == tenant and row["idempotency_key"] == idem
                   for row in self.rows.values()):
                return None
            if any(row["request_nonce"] == nonce and row["tenant_id"] == tenant
                   for row in self.rows.values()):
                raise FakeUniqueViolation()
            if job_id in self.rows:
                raise FakeUniqueViolation()
            record = json.loads(encoded)
            self.rows[job_id] = {
                "job_id": job_id, "tenant_id": tenant,
                "idempotency_key": idem, "request_nonce": nonce,
                "request_fingerprint": fingerprint, "state": "QUEUED",
                "revision": 0, "record": record,
                "lease_owner": None, "lease_token_hash": None,
                "lease_expires_at": None, "lease_deadline_at": None,
                "outcome_candidate": None,
            }
            return {"record": record}
        if "WHERE tenant_id = $1 AND idempotency_key = $2" in query:
            tenant, idem = args
            for row in self.rows.values():
                if row["tenant_id"] == tenant and row["idempotency_key"] == idem:
                    return {"record": row["record"]}
            return None
        if "WHERE tenant_id = $1 AND job_id = $2" in query:
            tenant, job_id = args
            row = self.rows.get(job_id)
            if row and row["tenant_id"] == tenant:
                result = {"record": row["record"]}
                if "lease_owner" in query:
                    result["lease_owner"] = row["lease_owner"]
                return result
            return None
        raise AssertionError("unexpected fetchrow query")

    async def fetchval(self, query, *args):
        if "WHERE state = ANY($1::text[])" in query:
            (states,) = args
            return sum(1 for row in self.rows.values() if row["state"] in states)
        tenant, states = args
        return sum(
            1 for row in self.rows.values()
            if row["tenant_id"] == tenant and row["state"] in states
        )

    async def execute(self, query, *args):
        if "pg_advisory_xact_lock" in query:
            return "SELECT 1"
        if "sandbox_broker_tenant_scheduler" in query:
            return "INSERT 0 1"
        if "outcome_candidate = CASE" in query:
            (state, revision, encoded, set_candidate, candidate, clear_lease,
             tenant, job_id, expected_revision, token_hash) = args
        else:
            (state, revision, encoded, tenant, job_id, expected_revision, clear_lease) = args
            set_candidate, candidate, token_hash = False, None, None
        row = self.rows.get(job_id)
        if not row or row["tenant_id"] != tenant or row["revision"] != expected_revision:
            return "UPDATE 0"
        if token_hash is not None and row["lease_token_hash"] != token_hash:
            return "UPDATE 0"
        record = json.loads(encoded)
        row.update(state=state, revision=revision, record=record)
        if set_candidate:
            row["outcome_candidate"] = candidate
        if clear_lease:
            row.update(
                lease_owner=None, lease_token_hash=None,
                lease_expires_at=None, lease_deadline_at=None,
            )
        return "UPDATE 1"


class FakeAcquire:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakePool:
    def __init__(self):
        self.connection = FakeConnection()

    def acquire(self):
        return FakeAcquire(self.connection)


class PostgresBrokerStoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pool = FakePool()
        self.store = PostgresBrokerStore(self.pool, clock=lambda: NOW)

    async def test_accepts_and_persists_initial_job_once(self):
        record, created = await self.store.accept_request(validated_request())
        self.assertTrue(created)
        self.assertEqual(record["state"], "QUEUED")
        self.assertEqual(record["revision"], 0)
        self.assertEqual(len(self.pool.connection.rows), 1)

    async def test_same_idempotent_request_returns_existing_job(self):
        request = validated_request()
        first, created_first = await self.store.accept_request(request)
        second, created_second = await self.store.accept_request(request)
        self.assertTrue(created_first)
        self.assertFalse(created_second)
        self.assertEqual(first, second)
        self.assertEqual(len(self.pool.connection.rows), 1)

    async def test_idempotency_key_with_different_payload_is_rejected(self):
        await self.store.accept_request(validated_request())
        altered = validated_request(
            job_id="job-store-2",
            request_nonce="nonce-store-2",
            project_digest="d" * 64,
        )
        with self.assertRaises(BrokerIdempotencyConflict):
            await self.store.accept_request(altered)
        self.assertEqual(len(self.pool.connection.rows), 1)

    async def test_reused_nonce_for_another_job_is_rejected(self):
        await self.store.accept_request(validated_request())
        replay = validated_request(job_id="job-store-2", idempotency_key="idem-store-2")
        with self.assertRaises(BrokerReplayError):
            await self.store.accept_request(replay)
        self.assertEqual(len(self.pool.connection.rows), 1)

    async def test_job_id_collision_is_rejected(self):
        await self.store.accept_request(validated_request())
        collision = validated_request(
            tenant_id="tenant-2",
            idempotency_key="idem-store-2",
            request_nonce="nonce-store-2",
        )
        with self.assertRaises(BrokerReplayError):
            await self.store.accept_request(collision)

    async def test_generic_transition_cannot_start_unclaimed_job(self):
        await self.store.accept_request(validated_request())
        with self.assertRaises(BrokerLeaseLost):
            await self.store.transition(
                tenant_id="tenant-1", job_id="job-store-1",
                next_state="VALIDATING", expected_revision=0,
            )
        stored = await self.store.get_job(tenant_id="tenant-1", job_id="job-store-1")
        self.assertEqual((stored["state"], stored["revision"]), ("QUEUED", 0))

    async def test_generic_transition_can_cancel_unclaimed_queued_job(self):
        await self.store.accept_request(validated_request())
        cancelled = await self.store.transition(
            tenant_id="tenant-1", job_id="job-store-1",
            next_state="CANCELLED", expected_revision=0,
        )
        self.assertEqual((cancelled["state"], cancelled["revision"]), ("CANCELLED", 1))
        with self.assertRaises(BrokerLeaseLost):
            await self.store.transition(
                tenant_id="tenant-1", job_id="job-store-1",
                next_state="CANCELLED", expected_revision=0,
            )

    async def test_tenant_cannot_read_another_tenants_job(self):
        await self.store.accept_request(validated_request())
        with self.assertRaises(BrokerJobNotFound):
            await self.store.get_job(tenant_id="tenant-2", job_id="job-store-1")

    async def test_tampered_persisted_record_is_rejected_on_read(self):
        await self.store.accept_request(validated_request())
        self.pool.connection.rows["job-store-1"]["record"]["tenant_id"] = "other-tenant"
        with self.assertRaises(BrokerPersistenceError):
            await self.store.get_job(tenant_id="tenant-1", job_id="job-store-1")

    async def test_unknown_persisted_state_is_rejected_on_read(self):
        await self.store.accept_request(validated_request())
        self.pool.connection.rows["job-store-1"]["record"]["state"] = "MAGIC_PASS"
        with self.assertRaises(BrokerPersistenceError):
            await self.store.get_job(tenant_id="tenant-1", job_id="job-store-1")

    async def test_expired_request_is_rejected_at_persistence_boundary(self):
        earlier = datetime(2026, 12, 20, 11, 59, tzinfo=timezone.utc)
        request = {
            "schema_version": 1,
            "job_id": "job-expired",
            "tenant_id": "tenant-1",
            "idempotency_key": "idem-expired",
            "request_nonce": "nonce-expired",
            "issued_at": "2026-12-20T11:58:30Z",
            "expires_at": "2026-12-20T11:59:30Z",
            "project_digest": "a" * 64,
            "criteria_digest": "b" * 64,
            "harness_version": "harness-1",
            "harness_digest": "c" * 64,
            "dsl_version": "1",
            "resource_profile_version": "discord-small-v1",
            "bundle_size_bytes": 1024,
        }
        stale = validate_job_request(json.dumps(request), now=earlier)
        with self.assertRaises(BrokerPersistenceError):
            await self.store.accept_request(stale)
        self.assertEqual(self.pool.connection.rows, {})

    async def test_tenant_active_job_quota_is_enforced(self):
        limited = PostgresBrokerStore(
            self.pool, clock=lambda: NOW, max_active_jobs_per_tenant=2
        )
        await limited.accept_request(validated_request())
        await limited.accept_request(validated_request(
            job_id="job-store-2",
            idempotency_key="idem-store-2",
            request_nonce="nonce-store-2",
        ))
        with self.assertRaises(BrokerQuotaExceeded):
            await limited.accept_request(validated_request(
                job_id="job-store-3",
                idempotency_key="idem-store-3",
                request_nonce="nonce-store-3",
            ))
        self.assertEqual(len(self.pool.connection.rows), 2)

    async def test_idempotent_retry_is_allowed_when_quota_is_full(self):
        limited = PostgresBrokerStore(
            self.pool, clock=lambda: NOW, max_active_jobs_per_tenant=1
        )
        request = validated_request()
        await limited.accept_request(request)
        record, created = await limited.accept_request(request)
        self.assertFalse(created)
        self.assertEqual(record["job_id"], "job-store-1")

    async def test_global_active_job_quota_is_enforced(self):
        limited = PostgresBrokerStore(
            self.pool, clock=lambda: NOW, max_active_jobs_global=1
        )
        request = validated_request()
        _, created = await limited.accept_request(request)
        self.assertTrue(created)
        with self.assertRaises(BrokerQuotaExceeded):
            await limited.accept_request(validated_request(
                job_id="global-unit-job", tenant_id="global-unit-tenant",
                idempotency_key="global-unit-idem",
                request_nonce="global-unit-nonce",
            ))
        replay, replay_created = await limited.accept_request(request)
        self.assertFalse(replay_created)
        self.assertEqual(replay["job_id"], "job-store-1")

    async def test_terminal_job_releases_global_quota_slot(self):
        limited = PostgresBrokerStore(
            self.pool, clock=lambda: NOW, max_active_jobs_per_tenant=3,
            max_active_jobs_global=1,
        )
        await limited.accept_request(validated_request())
        await limited.transition(
            tenant_id="tenant-1",
            job_id="job-store-1",
            next_state="CANCELLED",
            expected_revision=0,
        )
        record, created = await limited.accept_request(validated_request(
            job_id="job-store-2", tenant_id="tenant-2",
            idempotency_key="idem-store-2",
            request_nonce="nonce-store-2",
        ))
        self.assertTrue(created)
        self.assertEqual(record["state"], "QUEUED")

    def test_cancellation_grace_configuration_is_bounded(self):
        for invalid in (29, 3601, True, 1.5, "120"):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    PostgresBrokerStore(self.pool, cancellation_grace_seconds=invalid)
        store = PostgresBrokerStore(self.pool, cancellation_grace_seconds=30)
        self.assertEqual(store._cancellation_grace_seconds, 30)

    def test_maximum_job_runtime_configuration_is_bounded(self):
        for invalid in (59, 86401, True, 1.5, "3600"):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    PostgresBrokerStore(self.pool, max_job_runtime_seconds=invalid)
        store = PostgresBrokerStore(self.pool, max_job_runtime_seconds=60)
        self.assertEqual(store._max_job_runtime_seconds, 60)

    async def test_invalid_request_is_rejected_before_database_access(self):
        malformed = validated_request()
        malformed["request_fingerprint"] = "0" * 64
        with self.assertRaises(BrokerPersistenceError):
            await self.store.accept_request(malformed)
        self.assertEqual(self.pool.connection.rows, {})


if __name__ == "__main__":
    unittest.main()
