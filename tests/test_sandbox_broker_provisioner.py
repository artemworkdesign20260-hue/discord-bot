import hashlib
import json
import unittest

from sandbox_broker_provisioner import (
    BrokerProvisionerError,
    PostgresBrokerProvisionerClient,
)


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


def claim_record(**overrides):
    record = {
        "intent_key": "intent-1",
        "job_id": "job-1",
        "tenant_id": "tenant-1",
        "request_fingerprint": "a" * 64,
        "provider": "provider-test",
        "account_scope": "account-test",
        "idempotency_key": "idem-1",
        "resource_profile_version": "profile-v1",
        "policy_version": "policy-v1",
        "lifecycle_state": "INTENT_RECORDED",
        "reconciliation_required": False,
        "cancel_requested": False,
        "revision": 1,
        "attempt_count": 1,
        "lease_expires_at": "2026-12-21T12:01:00+00:00",
        "lease_deadline_at": "2026-12-21T12:10:00+00:00",
    }
    record.update(overrides)
    return record


def intent_record(token_hash, **overrides):
    record = {
        "intent_key": "intent-1",
        "job_id": "job-1",
        "tenant_id": "tenant-1",
        "request_fingerprint": "a" * 64,
        "provider": "provider-test",
        "account_scope": "account-test",
        "idempotency_key": "idem-1",
        "resource_profile_version": "profile-v1",
        "policy_version": "policy-v1",
        "lifecycle_state": "INTENT_RECORDED",
        "revision": 1,
        "created_at": "2026-12-21T12:00:00+00:00",
        "updated_at": "2026-12-21T12:00:00+00:00",
        "attempt_count": 1,
        "attempt_limit": 10,
        "next_attempt_at": "2026-12-21T12:00:00+00:00",
        "lease_owner": "provisioner-a",
        "lease_token_hash": token_hash,
        "lease_expires_at": "2026-12-21T12:01:00+00:00",
        "lease_deadline_at": "2026-12-21T12:10:00+00:00",
        "last_attempt_at": "2026-12-21T12:00:00+00:00",
        "last_error_code": None,
        "manual_review_required": False,
        "cancel_requested": False,
        "job_state": "STARTING",
    }
    record.update(overrides)
    return record


class PostgresBrokerProvisionerClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.token = "one-time-provisioner-token-value-123456"
        self.token_hash = hashlib.sha256(self.token.encode()).hexdigest()

    def client(self, response):
        connection = FakeConnection(response)
        return PostgresBrokerProvisionerClient(
            FakePool(connection), provisioner_id="provisioner-a"
        ), connection

    async def test_claim_uses_atomic_procedure_and_only_persists_token_hash(self):
        client, connection = self.client(claim_record())
        claim = await client.claim_next()
        self.assertEqual(claim["job_id"], "job-1")
        self.assertTrue(claim["lease_token"])
        query, args = connection.calls[0]
        self.assertEqual(
            query,
            "SELECT public.sandbox_broker_claim_provisioning_intent($1, $2, $3)",
        )
        self.assertEqual(args[0], "provisioner-a")
        self.assertEqual(args[2], 60)
        self.assertEqual(args[1], hashlib.sha256(claim["lease_token"].encode()).hexdigest())
        self.assertNotEqual(args[1], claim["lease_token"])

    async def test_reclaimed_claim_requires_reconciliation_flag(self):
        client, _ = self.client(claim_record(
            lifecycle_state="CREATE_REQUESTED", reconciliation_required=True
        ))
        claim = await client.claim_next()
        self.assertTrue(claim["reconciliation_required"])

    async def test_claim_rejects_inconsistent_reconciliation_flag(self):
        client, _ = self.client(claim_record(reconciliation_required=True))
        with self.assertRaises(BrokerProvisionerError):
            await client.claim_next()

    async def test_empty_claim_returns_none(self):
        client, _ = self.client(None)
        self.assertIsNone(await client.claim_next())

    async def test_claim_rejects_bad_response(self):
        invalid = [
            claim_record(revision=True),
            claim_record(request_fingerprint="not-a-hash"),
            claim_record(lease_deadline_at="2026-12-21T11:59:00+00:00"),
            claim_record(lease_expires_at="not-a-time"),
            claim_record(lifecycle_state=[]),
            claim_record(extra="unexpected"),
        ]
        for item in invalid:
            client, _ = self.client(item)
            with self.subTest(item=item), self.assertRaises(BrokerProvisionerError):
                await client.claim_next()

    async def test_get_owned_intent_checks_token_and_strips_hash(self):
        client, connection = self.client(intent_record(self.token_hash))
        result = await client.get_owned_intent(
            job_id="job-1", lease_token=self.token, expected_revision=1
        )
        self.assertEqual(result["job_id"], "job-1")
        self.assertNotIn("lease_token_hash", result)
        self.assertEqual(
            connection.calls[0],
            ("SELECT public.sandbox_broker_get_provisioning_intent($1)", ("job-1",)),
        )

    async def test_get_owned_intent_rejects_wrong_owner_token_revision_and_invalid_state(self):
        cases = [
            intent_record("b" * 64),
            intent_record(self.token_hash, lease_owner="other"),
            intent_record(self.token_hash, revision=2),
            intent_record(self.token_hash, job_state="RUNNING"),
            intent_record(self.token_hash, lifecycle_state=[]),
            intent_record(self.token_hash, lease_deadline_at="2026-12-21T12:00:30+00:00"),
            intent_record(self.token_hash, attempt_count=11),
            intent_record(self.token_hash, manual_review_required=True),
            intent_record(self.token_hash, extra="unexpected"),
        ]
        for record in cases:
            client, _ = self.client(record)
            with self.subTest(record=record), self.assertRaises(BrokerProvisionerError):
                await client.get_owned_intent(
                    job_id="job-1", lease_token=self.token, expected_revision=1
                )

    async def test_get_owned_intent_returns_live_cancellation_snapshot(self):
        client, _ = self.client(intent_record(self.token_hash, cancel_requested=True))
        result = await client.get_owned_intent(
            job_id="job-1", lease_token=self.token, expected_revision=1
        )
        self.assertIs(result["cancel_requested"], True)
        self.assertEqual(result["job_state"], "STARTING")

    async def test_heartbeat_calls_fenced_procedure(self):
        client, connection = self.client(True)
        result = await client.heartbeat(
            job_id="job-1", lease_token=self.token, expected_revision=1
        )
        self.assertIs(result, True)
        query, args = connection.calls[0]
        self.assertEqual(
            query,
            "SELECT public.sandbox_broker_heartbeat_provisioning($1, $2, $3, $4, $5)",
        )
        self.assertEqual(args, (
            "job-1", "provisioner-a", self.token_hash, 1, 60
        ))

    async def test_mark_create_requested_requires_single_revision_increment(self):
        client, connection = self.client(2)
        result = await client.mark_create_requested(
            job_id="job-1", intent_key="intent-1",
            lease_token=self.token, expected_revision=1,
        )
        self.assertEqual(result, 2)
        self.assertEqual(connection.calls[0][1], (
            "job-1", "intent-1", "provisioner-a", self.token_hash, 1
        ))

    async def test_register_resource_uses_exact_lease_fence(self):
        client, connection = self.client("resource-key-1")
        result = await client.register_resource(
            resource_key="resource-key-1", job_id="job-1",
            provider="provider-test", account_scope="account-test",
            resource_id="runtime-1", idempotency_key="idem-1",
            lease_token=self.token, expected_revision=2,
        )
        self.assertEqual(result, "resource-key-1")
        self.assertEqual(connection.calls[0][1], (
            "resource-key-1", "job-1", "provider-test", "account-test",
            "runtime-1", "idem-1", "provisioner-a", self.token_hash, 2,
        ))

    async def test_schedule_retry_validates_durable_response(self):
        response = {
            "job_id": "job-1", "intent_key": "intent-1", "revision": 2,
            "next_attempt_at": "2026-12-21T12:02:00+00:00",
            "manual_review_required": False,
            "lifecycle_state": "CREATE_REQUESTED", "last_error_code": "LOOKUP_TIMEOUT",
        }
        client, connection = self.client(response)
        result = await client.schedule_retry(
            job_id="job-1", lease_token=self.token, expected_revision=1,
            retry_delay_seconds=60, error_code="LOOKUP_TIMEOUT",
        )
        self.assertEqual(result, response)
        self.assertEqual(connection.calls[0][1], (
            "job-1", "provisioner-a", self.token_hash, 1, 60,
            "LOOKUP_TIMEOUT", False,
        ))

    async def test_invalid_arguments_fail_before_database_access(self):
        client, connection = self.client(None)
        invalid_calls = [
            lambda: client.claim_next(lease_seconds=True),
            lambda: client.get_owned_intent(job_id="../job", lease_token=self.token, expected_revision=1),
            lambda: client.heartbeat(job_id="job-1", lease_token="short", expected_revision=1),
            lambda: client.mark_create_requested(job_id="job-1", intent_key="intent-1", lease_token=self.token, expected_revision=True),
            lambda: client.schedule_retry(job_id="job-1", lease_token=self.token, expected_revision=1, retry_delay_seconds=0, error_code="BAD"),
        ]
        for call in invalid_calls:
            with self.assertRaises((ValueError, BrokerProvisionerError)):
                await call()
        self.assertEqual(connection.calls, [])

    async def test_unauthorized_database_role_fails_closed(self):
        class Unauthorized(Exception):
            sqlstate = "42501"
        client, _ = self.client(Unauthorized("permission denied"))
        with self.assertRaises(BrokerProvisionerError):
            await client.claim_next()


if __name__ == "__main__":
    unittest.main()
