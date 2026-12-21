import hashlib
import json
import unittest
from datetime import datetime, timezone

from sandbox_broker_postgres import (
    BrokerCancellationRequested, BrokerLeaseLost, BrokerPersistenceError,
    BrokerRevisionConflict,
)
from sandbox_broker_protocol import create_job_record, validate_job_request
from sandbox_broker_worker import PostgresBrokerWorkerClient


NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def job_record():
    request = {
        "schema_version": 1,
        "job_id": "worker-client-job",
        "tenant_id": "worker-client-tenant",
        "idempotency_key": "worker-client-idem",
        "request_nonce": "worker-client-nonce",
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
    validated = validate_job_request(json.dumps(request), now=NOW)
    return create_job_record(validated)


class FakeAcquire:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakePool:
    def __init__(self, connection):
        self.connection = connection

    def acquire(self):
        return FakeAcquire(self.connection)


class FakeConnection:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def fetchval(self, query, *args):
        self.calls.append((query, args))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


class PostgresBrokerWorkerClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_claim_returns_plaintext_token_once_and_sends_only_hash(self):
        record = job_record()
        response = {
            "record": record,
            "cancel_requested": False,
            "attempt_count": 1,
            "lease_expires_at": "2026-12-20T12:01:00+00:00",
            "lease_deadline_at": "2026-12-20T13:00:00+00:00",
        }
        connection = FakeConnection(json.dumps(response))
        client = PostgresBrokerWorkerClient(
            FakePool(connection), worker_id="worker-unit-1"
        )

        claimed = await client.claim_next(lease_seconds=60)

        self.assertEqual(claimed["record"], record)
        self.assertEqual(claimed["worker_id"], "worker-unit-1")
        self.assertEqual(claimed["attempt_count"], 1)
        self.assertEqual(len(connection.calls), 1)
        query, args = connection.calls[0]
        self.assertIn("sandbox_broker_claim_next", query)
        self.assertEqual(args[0], "worker-unit-1")
        self.assertEqual(args[1], hashlib.sha256(
            claimed["lease_token"].encode("ascii")
        ).hexdigest())
        self.assertEqual(args[2], 60)
        self.assertNotIn("lease_token", response)

    async def test_claim_returns_none_when_no_job_is_available(self):
        connection = FakeConnection(None)
        client = PostgresBrokerWorkerClient(
            FakePool(connection), worker_id="worker-unit-2"
        )
        self.assertIsNone(await client.claim_next())

    async def test_claim_rejects_malformed_database_response(self):
        connection = FakeConnection(json.dumps({"record": {}}))
        client = PostgresBrokerWorkerClient(
            FakePool(connection), worker_id="worker-unit-3"
        )
        with self.assertRaises(BrokerPersistenceError):
            await client.claim_next()


    async def test_claim_rejects_naive_or_reversed_lease_timestamps(self):
        for expires_at, deadline_at in (
            ("2026-12-20T12:01:00", "2026-12-20T13:00:00+00:00"),
            ("2026-12-20T12:02:00+00:00", "2026-12-20T12:01:00+00:00"),
            ("not-a-timestamp", "2026-12-20T13:00:00+00:00"),
        ):
            response = {
                "record": job_record(),
                "cancel_requested": False,
                "attempt_count": 1,
                "lease_expires_at": expires_at,
                "lease_deadline_at": deadline_at,
            }
            client = PostgresBrokerWorkerClient(
                FakePool(FakeConnection(json.dumps(response))),
                worker_id="worker-unit-invalid-lease-window",
            )
            with self.subTest(expires_at=expires_at, deadline_at=deadline_at):
                with self.assertRaises(BrokerPersistenceError):
                    await client.claim_next()

    async def test_claim_rejects_provider_resource_identity_in_job_record(self):
        record = job_record()
        record["provider_resource_id"] = "provider-runtime-should-not-cross-boundary"
        response = {
            "record": record,
            "cancel_requested": False,
            "attempt_count": 1,
            "lease_expires_at": "2026-12-20T12:01:00+00:00",
            "lease_deadline_at": "2026-12-20T13:00:00+00:00",
        }
        connection = FakeConnection(json.dumps(response))
        client = PostgresBrokerWorkerClient(
            FakePool(connection), worker_id="worker-unit-no-provider-identity"
        )

        with self.assertRaises(BrokerPersistenceError):
            await client.claim_next()

    async def test_transition_uses_procedure_and_matches_protocol_revision(self):
        record = job_record()
        expected = dict(record)
        expected["state"] = "VALIDATING"
        expected["revision"] = 1
        connection = FakeConnection(json.dumps(expected))
        client = PostgresBrokerWorkerClient(
            FakePool(connection), worker_id="worker-unit-transition"
        )
        token = "transition-lease-token"

        result = await client.transition(
            record=record,
            lease_token=token,
            next_state="VALIDATING",
            expected_revision=0,
        )

        self.assertEqual(result, expected)
        query, args = connection.calls[0]
        self.assertIn("sandbox_broker_worker_transition", query)
        self.assertEqual(args, (
            record["job_id"],
            "worker-unit-transition",
            hashlib.sha256(token.encode("utf-8")).hexdigest(),
            0,
            "VALIDATING",
            None,
        ))


    async def test_transition_maps_database_revision_conflict(self):
        class SerializationFailure(Exception):
            sqlstate = "40001"

        connection = FakeConnection(SerializationFailure("stale revision"))
        client = PostgresBrokerWorkerClient(
            FakePool(connection), worker_id="worker-unit-revision"
        )
        with self.assertRaises(BrokerRevisionConflict):
            await client.transition(
                record=job_record(),
                lease_token="revision-token",
                next_state="VALIDATING",
                expected_revision=0,
            )


    async def test_transition_maps_database_cancellation_request(self):
        class CancellationRequested(Exception):
            sqlstate = "55000"

        connection = FakeConnection(CancellationRequested("cancel requested"))
        client = PostgresBrokerWorkerClient(
            FakePool(connection), worker_id="worker-unit-cancel"
        )
        with self.assertRaises(BrokerCancellationRequested):
            await client.transition(
                record=job_record(),
                lease_token="cancel-token",
                next_state="VALIDATING",
                expected_revision=0,
            )

    async def test_transition_cleanup_handoff_rejects_pass_candidate(self):
        record = job_record()
        connection = FakeConnection(None)
        client = PostgresBrokerWorkerClient(
            FakePool(connection), worker_id="worker-unit-cleanup"
        )
        with self.assertRaises(BrokerPersistenceError):
            await client.transition(
                record=record,
                lease_token="cleanup-token",
                next_state="CLEANUP_PENDING",
                expected_revision=0,
                outcome_candidate="PASS",
            )
        self.assertEqual(connection.calls, [])

    async def test_transition_rejects_expired_or_replaced_lease(self):
        record = job_record()
        connection = FakeConnection(None)
        client = PostgresBrokerWorkerClient(
            FakePool(connection), worker_id="worker-unit-lost"
        )
        with self.assertRaises(BrokerLeaseLost):
            await client.transition(
                record=record,
                lease_token="lost-token",
                next_state="VALIDATING",
                expected_revision=0,
            )

    async def test_heartbeat_sends_hash_and_returns_lease_state(self):
        response = {
            "lease_expires_at": "2026-12-20T12:02:00+00:00",
            "lease_deadline_at": "2026-12-20T13:00:00+00:00",
            "cancel_requested": False,
            "cancellation_deadline_at": None,
        }
        connection = FakeConnection(json.dumps(response))
        client = PostgresBrokerWorkerClient(
            FakePool(connection), worker_id="worker-unit-4"
        )
        token = "one-time-lease-token"
        result = await client.heartbeat(
            job_id="worker-client-job", lease_token=token, lease_seconds=120
        )

        self.assertEqual(result, response)
        query, args = connection.calls[0]
        self.assertIn("sandbox_broker_heartbeat", query)
        self.assertEqual(args, (
            "worker-client-job",
            "worker-unit-4",
            hashlib.sha256(token.encode("utf-8")).hexdigest(),
            120,
        ))

    async def test_heartbeat_rejects_naive_or_reversed_lease_timestamps(self):
        for expires_at, deadline_at in (
            ("2026-12-20T12:02:00", "2026-12-20T13:00:00+00:00"),
            ("2026-12-20T13:01:00+00:00", "2026-12-20T13:00:00+00:00"),
        ):
            response = {
                "lease_expires_at": expires_at,
                "lease_deadline_at": deadline_at,
                "cancel_requested": False,
                "cancellation_deadline_at": None,
            }
            client = PostgresBrokerWorkerClient(
                FakePool(FakeConnection(json.dumps(response))),
                worker_id="worker-unit-invalid-heartbeat-window",
            )
            with self.subTest(expires_at=expires_at, deadline_at=deadline_at):
                with self.assertRaises(BrokerPersistenceError):
                    await client.heartbeat(
                        job_id="worker-client-job", lease_token="token"
                    )

    async def test_heartbeat_raises_when_database_rejects_lease(self):
        connection = FakeConnection(None)
        client = PostgresBrokerWorkerClient(
            FakePool(connection), worker_id="worker-unit-5"
        )
        with self.assertRaises(BrokerLeaseLost):
            await client.heartbeat(
                job_id="worker-client-job", lease_token="expired-token"
            )

    async def test_invalid_inputs_are_rejected_before_database_access(self):
        connection = FakeConnection(None)
        client = PostgresBrokerWorkerClient(
            FakePool(connection), worker_id="worker-unit-6"
        )
        with self.assertRaises(ValueError):
            await client.claim_next(lease_seconds=9)
        with self.assertRaises(ValueError):
            await client.heartbeat(
                job_id="bad id", lease_token="token"
            )
        self.assertEqual(connection.calls, [])


    async def test_get_own_job_uses_tenant_bound_procedure(self):
        record = job_record()
        connection = FakeConnection(json.dumps(record))
        client = PostgresBrokerWorkerClient(
            FakePool(connection), worker_id="worker-unit-read"
        )

        result = await client.get_own_job(job_id=record["job_id"])

        self.assertEqual(result, record)
        query, args = connection.calls[0]
        self.assertIn("sandbox_broker_get_own_job", query)
        self.assertEqual(args, (record["job_id"],))
        self.assertNotIn("FROM sandbox_broker_jobs", query.upper())

    async def test_get_own_job_returns_none_for_another_tenant_or_missing_job(self):
        connection = FakeConnection(None)
        client = PostgresBrokerWorkerClient(
            FakePool(connection), worker_id="worker-unit-read-missing"
        )
        self.assertIsNone(await client.get_own_job(job_id="missing-job"))

    async def test_get_own_job_rejects_mismatched_returned_job(self):
        record = job_record()
        connection = FakeConnection(json.dumps({**record, "job_id": "other-job"}))
        client = PostgresBrokerWorkerClient(
            FakePool(connection), worker_id="worker-unit-read-mismatch"
        )
        with self.assertRaises(BrokerPersistenceError):
            await client.get_own_job(job_id=record["job_id"])

    async def test_get_own_job_rejects_unsafe_identifier_before_database_call(self):
        connection = FakeConnection(None)
        client = PostgresBrokerWorkerClient(
            FakePool(connection), worker_id="worker-unit-read-invalid"
        )
        with self.assertRaises(ValueError):
            await client.get_own_job(job_id="../other-tenant")
        self.assertEqual(connection.calls, [])


if __name__ == "__main__":
    unittest.main()
