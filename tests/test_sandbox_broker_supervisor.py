import json
import unittest
from datetime import datetime, timezone

from sandbox_broker_supervisor import (
    BrokerSupervisorError,
    PostgresBrokerSupervisorClient,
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
            {"after_updated_at": "2026-12-20T14:00:00+02:00", "after_job_id": "cleanup-job"},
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
            cleanup_item(updated_at="2026-12-20T14:00:00+02:00"),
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


if __name__ == "__main__":
    unittest.main()
