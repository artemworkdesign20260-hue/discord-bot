import unittest
from datetime import datetime, timezone

from sandbox_broker_api import PostgresBrokerAdmissionClient
from sandbox_broker_postgres import BrokerPersistenceError, BrokerQuotaExceeded
from sandbox_broker_protocol import create_job_record, validate_job_request

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def validated_request():
    return validate_job_request(
        '{"schema_version":1,"job_id":"job-api-1","tenant_id":"tenant-api-1",'
        '"idempotency_key":"idem-api-1","request_nonce":"nonce-api-1",'
        '"issued_at":"2026-12-20T11:59:30Z","expires_at":"2026-12-20T12:01:30Z",'
        '"project_digest":"' + "a" * 64 + '","criteria_digest":"' + "b" * 64 + '",'
        '"harness_version":"harness-1","harness_digest":"' + "c" * 64 + '",'
        '"dsl_version":"1","resource_profile_version":"discord-small-v1",'
        '"bundle_size_bytes":1024}',
        now=NOW,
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
    def __init__(self, row=None, error=None):
        self.row = row
        self.error = error
        self.calls = []

    async def fetchrow(self, query, *args):
        self.calls.append((query, args))
        if self.error:
            raise self.error
        return self.row


class DatabaseError(Exception):
    def __init__(self, message, sqlstate):
        super().__init__(message)
        self.sqlstate = sqlstate


class PostgresBrokerAdmissionClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_accept_uses_only_tenant_bound_procedure(self):
        request = validated_request()
        expected = create_job_record(request)
        connection = FakeConnection({"job_record": expected, "created": True})
        client = PostgresBrokerAdmissionClient(FakePool(connection), clock=lambda: NOW)

        record, created = await client.accept_request(request)

        self.assertTrue(created)
        self.assertEqual(record, expected)
        query, args = connection.calls[0]
        self.assertIn("sandbox_broker_accept_own_job", query)
        self.assertEqual(len(args), 1)
        self.assertNotIn("INSERT INTO", query.upper())

    async def test_quota_error_is_mapped(self):
        connection = FakeConnection(error=DatabaseError("quota", "54000"))
        client = PostgresBrokerAdmissionClient(FakePool(connection), clock=lambda: NOW)
        with self.assertRaises(BrokerQuotaExceeded):
            await client.accept_request(validated_request())

    async def test_unmapped_database_principal_fails_closed(self):
        connection = FakeConnection(error=DatabaseError("denied", "42501"))
        client = PostgresBrokerAdmissionClient(FakePool(connection), clock=lambda: NOW)
        with self.assertRaises(BrokerPersistenceError):
            await client.accept_request(validated_request())


if __name__ == "__main__":
    unittest.main()
