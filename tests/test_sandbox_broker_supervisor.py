import hashlib
import json
import unittest
from datetime import datetime, timedelta, timezone

from sandbox_broker_supervisor import (
    BrokerSupervisorError,
    PostgresBrokerSupervisorClient,
)
from sandbox_provider_cleanup import CleanupStatus, ProviderObservation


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


def cleanup_item(**overrides):
    item = {
        "job_id": "cleanup-job-1",
        "tenant_id": "cleanup-tenant-1",
        "outcome_candidate": "FAIL",
        "revision": 5,
        "updated_at": "2026-12-20T12:00:00+00:00",
    }
    item.update(overrides)
    return item


class PostgresBrokerSupervisorClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_list_calls_only_bounded_supervisor_procedure(self):
        connection = FakeConnection(json.dumps([cleanup_item()]))
        client = PostgresBrokerSupervisorClient(FakePool(connection))

        rows = await client.list_cleanup_pending(limit=25)

        self.assertEqual(rows, [cleanup_item()])
        self.assertEqual(
            connection.calls,
            [(
                "SELECT public.sandbox_broker_list_cleanup_pending($1, $2, $3)",
                (25, None, None),
            )],
        )

    async def test_get_cleanup_resource_reads_and_validates_exact_identity(self):
        raw = {
            "resource_key": "provider/account/runtime-123",
            "job_id": "cleanup-job-1",
            "provider": "provider-test",
            "account_scope": "account-test",
            "resource_id": "runtime-123",
            "idempotency_key": "cleanup-idem-1",
            "lifecycle_state": "ACTIVE",
            "revision": 3,
            "created_at": "2026-12-20T12:00:00+00:00",
            "updated_at": "2026-12-20T12:01:00+00:00",
            "last_verified_at": None,
        }
        connection = FakeConnection(json.dumps(raw))
        client = PostgresBrokerSupervisorClient(FakePool(connection))
        result = await client.get_cleanup_resource(
            job_id="cleanup-job-1",
            supervisor_id="supervisor-a",
            lease_token="one-time-supervisor-token-value-123456",
            cleanup_revision=4,
        )
        self.assertEqual(result, raw)
        query, args = connection.calls[0]
        self.assertEqual(
            query,
            "SELECT public.sandbox_broker_get_cleanup_resource($1, $2, $3, $4)",
        )
        self.assertEqual(args[:2], ("cleanup-job-1", "supervisor-a"))
        self.assertEqual(
            args[2],
            hashlib.sha256(b"one-time-supervisor-token-value-123456").hexdigest(),
        )
        self.assertEqual(args[3], 4)
        self.assertNotIn("one-time-supervisor-token-value-123456", repr(args))

    async def test_get_cleanup_resource_rejects_malformed_or_wrong_identity(self):
        valid = {
            "resource_key": "provider/account/runtime-123",
            "job_id": "cleanup-job-1",
            "provider": "provider-test",
            "account_scope": "account-test",
            "resource_id": "runtime-123",
            "idempotency_key": "cleanup-idem-1",
            "lifecycle_state": "ACTIVE",
            "revision": 3,
            "created_at": "2026-12-20T12:00:00+00:00",
            "updated_at": "2026-12-20T12:01:00+00:00",
            "last_verified_at": None,
        }
        invalid_records = []
        invalid = dict(valid)
        invalid["job_id"] = "another-job"
        invalid_records.append(invalid)
        invalid = dict(valid)
        invalid["resource_id"] = "../other"
        invalid_records.append(invalid)
        invalid = dict(valid)
        invalid["revision"] = True
        invalid_records.append(invalid)
        invalid = dict(valid)
        invalid["lifecycle_state"] = "TERMINATED"
        invalid_records.append(invalid)
        invalid = dict(valid)
        invalid["lifecycle_state"] = ["ACTIVE"]
        invalid_records.append(invalid)
        invalid = dict(valid)
        invalid["created_at"] = "not-a-timestamp"
        invalid_records.append(invalid)
        for record in invalid_records:
            client = PostgresBrokerSupervisorClient(
                FakePool(FakeConnection(json.dumps(record)))
            )
            with self.subTest(record=record):
                with self.assertRaises(BrokerSupervisorError):
                    await client.get_cleanup_resource(
                        job_id="cleanup-job-1",
                        supervisor_id="supervisor-a",
                        lease_token="one-time-supervisor-token-value-123456",
                        cleanup_revision=4,
                    )

    async def test_get_cleanup_resource_rejects_invalid_arguments_before_database_call(self):
        connection = FakeConnection("{}")
        client = PostgresBrokerSupervisorClient(FakePool(connection))
        valid = {
            "job_id": "cleanup-job-1",
            "supervisor_id": "supervisor-a",
            "lease_token": "one-time-supervisor-token-value-123456",
            "cleanup_revision": 4,
        }
        for override in (
            {"job_id": "../other"},
            {"supervisor_id": "bad supervisor"},
            {"lease_token": "short"},
            {"cleanup_revision": 0},
            {"cleanup_revision": True},
        ):
            args = dict(valid)
            args.update(override)
            with self.subTest(override=override):
                with self.assertRaises(ValueError):
                    await client.get_cleanup_resource(**args)
        self.assertEqual(connection.calls, [])
        self.assertEqual(connection.calls, [])

    async def test_empty_queue_is_valid(self):
        client = PostgresBrokerSupervisorClient(FakePool(FakeConnection("[]")))
        self.assertEqual(await client.list_cleanup_pending(), [])

    async def test_cursor_uses_validated_timezone_aware_timestamp_and_safe_id(self):
        connection = FakeConnection("[]")
        client = PostgresBrokerSupervisorClient(FakePool(connection))
        result = await client.list_cleanup_pending(
            limit=10,
            after_updated_at="2026-12-20T12:00:00Z",
            after_job_id="cleanup-job-previous",
        )
        self.assertEqual(result, [])
        query, args = connection.calls[0]
        self.assertEqual(
            query,
            "SELECT public.sandbox_broker_list_cleanup_pending($1, $2, $3)",
        )
        self.assertEqual(args[0], 10)
        self.assertEqual(
            args[1],
            datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(args[2], "cleanup-job-previous")

    async def test_invalid_cursor_is_rejected_before_database_call(self):
        connection = FakeConnection("[]")
        client = PostgresBrokerSupervisorClient(FakePool(connection))
        invalid_cursors = [
            {"after_updated_at": None, "after_job_id": "cleanup-job"},
            {"after_updated_at": "2026-12-20T12:00:00Z", "after_job_id": None},
            {"after_updated_at": "2026-12-20T12:00:00", "after_job_id": "cleanup-job"},
            {"after_updated_at": "not-a-time", "after_job_id": "cleanup-job"},
            {"after_updated_at": "2026-12-20T12:00:00Z", "after_job_id": "../other"},
        ]
        for cursor in invalid_cursors:
            with self.subTest(cursor=cursor):
                with self.assertRaises(ValueError):
                    await client.list_cleanup_pending(**cursor)
        self.assertEqual(connection.calls, [])

    async def test_invalid_limit_is_rejected_before_database_call(self):
        connection = FakeConnection("[]")
        client = PostgresBrokerSupervisorClient(FakePool(connection))
        for limit in (0, 101, True, 1.5, None):
            with self.subTest(limit=limit):
                with self.assertRaises(ValueError):
                    await client.list_cleanup_pending(limit=limit)
        self.assertEqual(connection.calls, [])

    async def test_malformed_queue_responses_fail_closed(self):
        bad_items = [
            {"job_id": "bad id"},
            cleanup_item(job_id="../other-tenant"),
            cleanup_item(tenant_id="tenant with spaces"),
            cleanup_item(outcome_candidate="PASS"),
            cleanup_item(revision=True),
            cleanup_item(revision=-1),
            cleanup_item(updated_at="not-a-time"),
            cleanup_item(updated_at="2026-12-20T12:00:00"),
            cleanup_item(extra="untrusted"),
        ]
        for item in bad_items:
            with self.subTest(item=item):
                client = PostgresBrokerSupervisorClient(
                    FakePool(FakeConnection([item]))
                )
                with self.assertRaises(BrokerSupervisorError):
                    await client.list_cleanup_pending()

    async def test_duplicate_job_ids_are_rejected(self):
        client = PostgresBrokerSupervisorClient(
            FakePool(FakeConnection([cleanup_item(), cleanup_item()]))
        )
        with self.assertRaises(BrokerSupervisorError):
            await client.list_cleanup_pending()

    async def test_response_must_be_a_bounded_array(self):
        for response in (None, {}, "not-json", [cleanup_item()] * 101):
            with self.subTest(response_type=type(response).__name__):
                client = PostgresBrokerSupervisorClient(
                    FakePool(FakeConnection(response))
                )
                with self.assertRaises(BrokerSupervisorError):
                    await client.list_cleanup_pending()

    async def test_unauthorized_database_principal_fails_closed(self):
        class Unauthorized(Exception):
            sqlstate = "42501"

        client = PostgresBrokerSupervisorClient(
            FakePool(FakeConnection(Unauthorized("permission denied")))
        )
        with self.assertRaises(BrokerSupervisorError):
            await client.list_cleanup_pending()


    async def test_claim_calls_atomic_procedure_and_keeps_only_hash_in_database_args(self):
        response = {
            "job_id": "cleanup-job-claim",
            "tenant_id": "cleanup-tenant-1",
            "outcome_candidate": "FAIL",
            "revision": 7,
            "cleanup_attempt_count": 1,
            "cleanup_revision": 1,
            "cleanup_lease_expires_at": "2026-12-20T12:01:00+00:00",
            "cleanup_lease_deadline_at": "2026-12-20T12:10:00+00:00",
        }
        connection = FakeConnection(response)
        client = PostgresBrokerSupervisorClient(FakePool(connection))

        claim = await client.claim_next_cleanup(supervisor_id="supervisor-a")

        self.assertEqual(claim["job_id"], "cleanup-job-claim")
        self.assertEqual(claim["cleanup_attempt_count"], 1)
        self.assertTrue(claim["lease_token"])
        query, args = connection.calls[0]
        self.assertEqual(
            query,
            "SELECT public.sandbox_broker_claim_cleanup($1, $2, $3)",
        )
        self.assertEqual(args[0], "supervisor-a")
        self.assertEqual(args[2], 60)
        self.assertEqual(
            args[1],
            hashlib.sha256(claim["lease_token"].encode("utf-8")).hexdigest(),
        )
        self.assertNotEqual(args[1], claim["lease_token"])

    async def test_empty_claim_queue_returns_none(self):
        connection = FakeConnection(None)
        client = PostgresBrokerSupervisorClient(FakePool(connection))
        self.assertIsNone(
            await client.claim_next_cleanup(supervisor_id="supervisor-a")
        )

    async def test_invalid_claim_arguments_fail_before_database_call(self):
        connection = FakeConnection(None)
        client = PostgresBrokerSupervisorClient(FakePool(connection))
        for supervisor_id, lease_seconds in (
            ("bad supervisor", 60),
            ("../root", 60),
            ("supervisor-a", 9),
            ("supervisor-a", 301),
            ("supervisor-a", True),
        ):
            with self.subTest(supervisor_id=supervisor_id, lease_seconds=lease_seconds):
                with self.assertRaises(ValueError):
                    await client.claim_next_cleanup(
                        supervisor_id=supervisor_id,
                        lease_seconds=lease_seconds,
                    )
        self.assertEqual(connection.calls, [])

    async def test_malformed_claim_response_fails_closed(self):
        malformed = [
            {},
            {"job_id": "bad id"},
            {
                "job_id": "cleanup-job-1",
                "tenant_id": "cleanup-tenant-1",
                "outcome_candidate": "PASS",
                "revision": 1,
                "cleanup_attempt_count": 1,
                "cleanup_revision": 1,
                "cleanup_lease_expires_at": "2026-12-20T12:01:00+00:00",
            },
            {
                "job_id": "cleanup-job-1",
                "tenant_id": "cleanup-tenant-1",
                "outcome_candidate": "FAIL",
                "revision": True,
                "cleanup_attempt_count": 1,
                "cleanup_revision": 1,
                "cleanup_lease_expires_at": "2026-12-20T12:01:00+00:00",
            },
            {
                "job_id": "cleanup-job-1",
                "tenant_id": "cleanup-tenant-1",
                "outcome_candidate": "FAIL",
                "revision": 1,
                "cleanup_attempt_count": 0,
                "cleanup_revision": 1,
                "cleanup_lease_expires_at": "2026-12-20T12:01:00",
            },
        ]
        for response in malformed:
            with self.subTest(response=response):
                client = PostgresBrokerSupervisorClient(
                    FakePool(FakeConnection(response))
                )
                with self.assertRaises(BrokerSupervisorError):
                    await client.claim_next_cleanup(supervisor_id="supervisor-a")


    async def test_heartbeat_sends_only_token_hash_and_returns_boolean(self):
        connection = FakeConnection(True)
        client = PostgresBrokerSupervisorClient(FakePool(connection))
        result = await client.heartbeat_cleanup(
            job_id="cleanup-job-1",
            supervisor_id="supervisor-a",
            lease_token="one-time-supervisor-token-value-123456",
            cleanup_revision=4,
            lease_seconds=120,
        )
        self.assertTrue(result)
        query, args = connection.calls[0]
        self.assertEqual(
            query,
            "SELECT public.sandbox_broker_heartbeat_cleanup($1, $2, $3, $4, $5)",
        )
        self.assertEqual(args[0], "cleanup-job-1")
        self.assertEqual(args[1], "supervisor-a")
        self.assertEqual(
            args[2],
            hashlib.sha256(b"one-time-supervisor-token-value-123456").hexdigest(),
        )
        self.assertNotEqual(args[2], "one-time-supervisor-token-value-123456")
        self.assertEqual(args[3:], (4, 120))

    async def test_heartbeat_rejects_stale_lease_and_non_boolean_response(self):
        client = PostgresBrokerSupervisorClient(FakePool(FakeConnection(False)))
        self.assertFalse(await client.heartbeat_cleanup(
            job_id="cleanup-job-1", supervisor_id="supervisor-a",
            lease_token="one-time-supervisor-token-value-123456",
            cleanup_revision=4,
        ))
        bad = PostgresBrokerSupervisorClient(FakePool(FakeConnection("true")))
        with self.assertRaises(BrokerSupervisorError):
            await bad.heartbeat_cleanup(
                job_id="cleanup-job-1", supervisor_id="supervisor-a",
                lease_token="one-time-supervisor-token-value-123456",
                cleanup_revision=4,
            )

    async def test_heartbeat_rejects_invalid_arguments_before_database_call(self):
        connection = FakeConnection(True)
        client = PostgresBrokerSupervisorClient(FakePool(connection))
        valid = {
            "job_id": "cleanup-job-1",
            "supervisor_id": "supervisor-a",
            "lease_token": "one-time-supervisor-token-value-123456",
            "cleanup_revision": 4,
            "lease_seconds": 60,
        }
        for override in (
            {"job_id": "../other"},
            {"supervisor_id": "bad supervisor"},
            {"lease_token": "short"},
            {"cleanup_revision": True},
            {"cleanup_revision": 0},
            {"lease_seconds": 9},
            {"lease_seconds": 301},
            {"lease_seconds": True},
        ):
            args = dict(valid)
            args.update(override)
            with self.subTest(override=override):
                with self.assertRaises(ValueError):
                    await client.heartbeat_cleanup(**args)
        self.assertEqual(connection.calls, [])



    async def test_record_provider_observation_uses_exact_fenced_procedure(self):
        connection = FakeConnection(42)
        client = PostgresBrokerSupervisorClient(FakePool(connection))
        observation = ProviderObservation(
            job_id="cleanup-job-1",
            provider="provider-test",
            account_scope="account-test",
            resource_id="runtime-123",
            status=CleanupStatus.ABSENT,
            observed_at=datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc),
            authoritative=True,
        )
        result = await client.record_provider_observation(
            resource_key="provider/account/runtime-123",
            observation=observation,
            provider_request_ref="request-123",
            response_digest="a" * 64,
            adapter_version="adapter-v1",
            verification_policy_version="policy-v1",
            supervisor_id="supervisor-a",
            lease_token="one-time-supervisor-token-value-123456",
            cleanup_revision=4,
        )
        self.assertEqual(result, 42)
        query, args = connection.calls[0]
        self.assertIn("sandbox_broker_record_provider_observation", query)
        self.assertEqual(args[:8], (
            "provider/account/runtime-123",
            "cleanup-job-1",
            "provider-test",
            "account-test",
            "runtime-123",
            "ABSENT",
            datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc),
            True,
        ))
        self.assertEqual(args[8:12], (
            "request-123", "a" * 64, "adapter-v1", "policy-v1"
        ))
        self.assertEqual(args[12], "supervisor-a")
        self.assertEqual(
            args[13],
            hashlib.sha256(b"one-time-supervisor-token-value-123456").hexdigest(),
        )
        self.assertEqual(args[14], 4)
        self.assertNotIn("one-time-supervisor-token-value-123456", repr(args))

    async def test_record_provider_observation_rejects_stale_lease_and_bad_id(self):
        stale = PostgresBrokerSupervisorClient(FakePool(FakeConnection(0)))
        observation = ProviderObservation(
            job_id="cleanup-job-1", provider="provider-test",
            account_scope="account-test", resource_id="runtime-123",
            status=CleanupStatus.UNKNOWN,
            observed_at=datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc),
            authoritative=False,
        )
        args = {
            "resource_key": "provider/account/runtime-123",
            "observation": observation,
            "provider_request_ref": "request-123",
            "response_digest": "a" * 64,
            "adapter_version": "adapter-v1",
            "verification_policy_version": "policy-v1",
            "supervisor_id": "supervisor-a",
            "lease_token": "one-time-supervisor-token-value-123456",
            "cleanup_revision": 4,
        }
        with self.assertRaises(BrokerSupervisorError):
            await stale.record_provider_observation(**args)

        connection = FakeConnection(42)
        client = PostgresBrokerSupervisorClient(FakePool(connection))
        for override in (
            {"resource_key": "../other"},
            {"provider_request_ref": "bad request ref"},
            {"response_digest": "A" * 64},
            {"adapter_version": ""},
            {"adapter_version": "adapter/version"},
            {"verification_policy_version": "policy v1"},
            {"verification_policy_version": "v" * 65},
            {"supervisor_id": "bad supervisor"},
            {"lease_token": "short"},
            {"cleanup_revision": True},
        ):
            invalid = dict(args)
            invalid.update(override)
            with self.subTest(override=override):
                with self.assertRaises(ValueError):
                    await client.record_provider_observation(**invalid)
        self.assertEqual(connection.calls, [])

    async def test_record_provider_observation_rejects_non_positive_database_id(self):
        client = PostgresBrokerSupervisorClient(FakePool(FakeConnection(True)))
        observation = ProviderObservation(
            job_id="cleanup-job-1", provider="provider-test",
            account_scope="account-test", resource_id="runtime-123",
            status=CleanupStatus.UNKNOWN,
            observed_at=datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc),
            authoritative=False,
        )
        with self.assertRaises(BrokerSupervisorError):
            await client.record_provider_observation(
                resource_key="provider/account/runtime-123",
                observation=observation,
                provider_request_ref="request-123",
                response_digest="a" * 64,
                adapter_version="adapter-v1",
                verification_policy_version="policy-v1",
                supervisor_id="supervisor-a",
                lease_token="one-time-supervisor-token-value-123456",
                cleanup_revision=4,
            )

    async def test_schedule_retry_sends_only_token_hash_and_returns_database_result(self):
        connection = FakeConnection(True)
        client = PostgresBrokerSupervisorClient(FakePool(connection))
        result = await client.schedule_cleanup_retry(
            job_id="cleanup-job-1",
            supervisor_id="supervisor-a",
            lease_token="one-time-supervisor-token-value-123456",
            cleanup_revision=4,
            retry_at=datetime(2026, 12, 20, 12, 5, tzinfo=timezone.utc),
            error_code="PROVIDER_TIMEOUT",
        )
        self.assertTrue(result)
        query, args = connection.calls[0]
        self.assertEqual(
            query,
            "SELECT public.sandbox_broker_schedule_cleanup_retry($1, $2, $3, $4, $5, $6)",
        )
        self.assertEqual(args[0:2], ("cleanup-job-1", "supervisor-a"))
        self.assertEqual(
            args[2],
            hashlib.sha256(
                b"one-time-supervisor-token-value-123456"
            ).hexdigest(),
        )
        self.assertNotEqual(args[2], "one-time-supervisor-token-value-123456")
        self.assertEqual(args[3], 4)
        self.assertEqual(args[5], "PROVIDER_TIMEOUT")

    async def test_schedule_retry_returns_false_for_stale_or_lost_lease(self):
        client = PostgresBrokerSupervisorClient(FakePool(FakeConnection(False)))
        self.assertFalse(
            await client.schedule_cleanup_retry(
                job_id="cleanup-job-1",
                supervisor_id="supervisor-a",
                lease_token="one-time-supervisor-token-value-123456",
                cleanup_revision=4,
                retry_at=datetime(2026, 12, 20, 12, 5, tzinfo=timezone.utc),
                error_code="PROVIDER_TIMEOUT",
            )
        )

    async def test_schedule_retry_rejects_invalid_arguments_before_database_call(self):
        connection = FakeConnection(True)
        client = PostgresBrokerSupervisorClient(FakePool(connection))
        valid = {
            "job_id": "cleanup-job-1",
            "supervisor_id": "supervisor-a",
            "lease_token": "one-time-supervisor-token-value-123456",
            "cleanup_revision": 4,
            "retry_at": datetime(2026, 12, 20, 12, 5, tzinfo=timezone.utc),
            "error_code": "PROVIDER_TIMEOUT",
        }
        invalid_cases = [
            {"job_id": "../other"},
            {"supervisor_id": "bad supervisor"},
            {"lease_token": "short"},
            {"cleanup_revision": True},
            {"cleanup_revision": 0},
            {"retry_at": datetime(2026, 12, 20, 12, 5)},
            {"retry_at": datetime(2026, 12, 20, 14, 5, tzinfo=timezone(timedelta(hours=2)))},
            {"error_code": "provider timeout"},
        ]
        for override in invalid_cases:
            args = dict(valid)
            args.update(override)
            with self.subTest(override=override):
                with self.assertRaises(ValueError):
                    await client.schedule_cleanup_retry(**args)
        self.assertEqual(connection.calls, [])

    async def test_schedule_retry_rejects_non_boolean_database_response(self):
        client = PostgresBrokerSupervisorClient(FakePool(FakeConnection("true")))
        with self.assertRaises(BrokerSupervisorError):
            await client.schedule_cleanup_retry(
                job_id="cleanup-job-1",
                supervisor_id="supervisor-a",
                lease_token="one-time-supervisor-token-value-123456",
                cleanup_revision=4,
                retry_at=datetime(2026, 12, 20, 12, 5, tzinfo=timezone.utc),
                error_code="PROVIDER_TIMEOUT",
            )


    async def test_resource_termination_request_is_fenced_by_live_cleanup_lease(self):
        connection = FakeConnection(True)
        client = PostgresBrokerSupervisorClient(FakePool(connection))
        result = await client.request_resource_termination(
            job_id="cleanup-job-1",
            resource_key="provider/account/runtime-123",
            expected_resource_revision=7,
            supervisor_id="supervisor-a",
            lease_token="one-time-supervisor-token-value-123456",
            cleanup_revision=4,
        )
        self.assertIs(result, True)
        query, args = connection.calls[0]
        self.assertEqual(
            query,
            "SELECT public.sandbox_broker_request_resource_termination($1, $2, $3, $4, $5, $6)",
        )
        self.assertEqual(args[:4], (
            "cleanup-job-1", "provider/account/runtime-123", 7, "supervisor-a"
        ))
        self.assertEqual(
            args[4],
            hashlib.sha256(b"one-time-supervisor-token-value-123456").hexdigest(),
        )
        self.assertEqual(args[5], 4)

    async def test_resource_termination_request_returns_false_for_stale_lease(self):
        client = PostgresBrokerSupervisorClient(FakePool(FakeConnection(False)))
        self.assertIs(
            await client.request_resource_termination(
                job_id="cleanup-job-1",
                resource_key="provider/account/runtime-123",
                expected_resource_revision=6,
                supervisor_id="supervisor-a",
                lease_token="one-time-supervisor-token-value-123456",
                cleanup_revision=4,
            ),
            False,
        )

    async def test_resource_termination_request_rejects_invalid_arguments_before_database_call(self):
        connection = FakeConnection(True)
        client = PostgresBrokerSupervisorClient(FakePool(connection))
        valid = {
            "job_id": "cleanup-job-1",
            "resource_key": "provider/account/runtime-123",
            "expected_resource_revision": 7,
            "supervisor_id": "supervisor-a",
            "lease_token": "one-time-supervisor-token-value-123456",
            "cleanup_revision": 4,
        }
        for override in (
            {"job_id": "../other"},
            {"resource_key": "bad resource key"},
            {"resource_key": ""},
            {"expected_resource_revision": -1},
            {"expected_resource_revision": True},
            {"supervisor_id": "../other"},
            {"lease_token": "short"},
            {"cleanup_revision": 0},
            {"cleanup_revision": True},
        ):
            args = dict(valid)
            args.update(override)
            with self.subTest(override=override):
                with self.assertRaises(ValueError):
                    await client.request_resource_termination(**args)
        self.assertEqual(connection.calls, [])

    async def test_resource_termination_request_rejects_non_boolean_database_response(self):
        client = PostgresBrokerSupervisorClient(FakePool(FakeConnection("true")))
        with self.assertRaises(BrokerSupervisorError):
            await client.request_resource_termination(
                job_id="cleanup-job-1",
                resource_key="provider/account/runtime-123",
                expected_resource_revision=7,
                supervisor_id="supervisor-a",
                lease_token="one-time-supervisor-token-value-123456",
                cleanup_revision=4,
            )


if __name__ == "__main__":
    unittest.main()
