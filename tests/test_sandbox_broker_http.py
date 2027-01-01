import json
import time
import unittest

from aiohttp.test_utils import TestClient, TestServer

from sandbox_broker_auth import sign_request
from sandbox_broker_http import JOBS_PATH, create_broker_app


class SandboxBrokerHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.secret = b"k" * 32
        self.key_id = "broker-key-http-01"
        self.tenant_id = "tenant-from-registry-01"
        self.timestamp = str(int(time.time()))
        self.nonce = "abcdefghijklmnopqrstuv"
        self.payload = {
            "idempotency_key": "idempotency-key-0001",
            "artifact_ref": "sha256:" + "a" * 64,
            "artifact_sha256": "a" * 64,
            "platform": "Discord",
            "qa_profile": "discord-offline-v1",
            "deadline_seconds": 300,
            "max_attempts": 2,
        }
        self.body = json.dumps(self.payload, separators=(",", ":")).encode()
        self.consumed = set()
        self.enqueued = []

        async def lookup(key_id):
            if key_id != self.key_id:
                return None
            return self.secret, self.tenant_id, 1

        async def consume(key_id, nonce, credential_version, expires_at):
            marker = (key_id, nonce)
            if marker in self.consumed:
                return False
            self.consumed.add(marker)
            return True

        async def enqueue(tenant_id, submission):
            self.enqueued.append((tenant_id, submission))
            return {
                "job_id": "job-http-001",
                "state": "QUEUED",
                "artifact_sha256": submission.artifact_sha256,
            }

        self.lookup = lookup
        self.consume = consume
        self.enqueue = enqueue
        self.client = TestClient(TestServer(create_broker_app(
            credential_lookup=lookup,
            consume_nonce=consume,
            enqueue_job=enqueue,
        )))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    def signed_headers(self, body=None, *, nonce=None, signature=None):
        body = self.body if body is None else body
        nonce = self.nonce if nonce is None else nonce
        return {
            "Content-Type": "application/json",
            "X-Grox-Key-Id": self.key_id,
            "X-Grox-Timestamp": self.timestamp,
            "X-Grox-Nonce": nonce,
            "X-Grox-Signature": signature or sign_request(
                self.secret, "POST", JOBS_PATH, self.timestamp, nonce, body
            ),
        }

    async def test_valid_request_uses_registry_tenant_and_returns_accepted(self):
        response = await self.client.post(
            JOBS_PATH, data=self.body, headers=self.signed_headers()
        )
        self.assertEqual(response.status, 202)
        self.assertEqual(await response.json(), {
            "job_id": "job-http-001",
            "status": "QUEUED",
            "artifact_sha256": "a" * 64,
        })
        self.assertEqual(len(self.enqueued), 1)
        self.assertEqual(self.enqueued[0][0], self.tenant_id)

    async def test_request_body_over_limit_returns_413_before_authentication(self):
        body = b"x" * (64 * 1024 + 1)
        headers = {
            "Content-Type": "application/json",
            "X-Grox-Key-Id": self.key_id,
            "X-Grox-Timestamp": self.timestamp,
            "X-Grox-Nonce": self.nonce,
            "X-Grox-Signature": "v1=" + "0" * 64,
        }
        response = await self.client.post(JOBS_PATH, data=body, headers=headers)
        self.assertEqual(response.status, 413)
        self.assertEqual(self.consumed, set())
        self.assertEqual(self.enqueued, [])

    async def test_invalid_signature_never_enqueues(self):
        response = await self.client.post(
            JOBS_PATH, data=self.body,
            headers=self.signed_headers(signature="v1=" + "0" * 64),
        )
        self.assertEqual(response.status, 401)
        self.assertEqual(self.enqueued, [])

    async def test_query_string_is_rejected_before_authentication(self):
        response = await self.client.post(
            JOBS_PATH + "?tenant=attacker",
            data=self.body,
            headers=self.signed_headers(),
        )
        self.assertEqual(response.status, 400)
        self.assertEqual(self.consumed, set())
        self.assertEqual(self.enqueued, [])

    async def test_body_tenant_override_is_rejected_by_exact_protocol(self):
        payload = dict(self.payload, tenant_id="attacker-tenant")
        body = json.dumps(payload, separators=(",", ":")).encode()
        response = await self.client.post(
            JOBS_PATH, data=body, headers=self.signed_headers(body)
        )
        self.assertEqual(response.status, 400)
        self.assertEqual(self.enqueued, [])

    async def test_duplicate_json_keys_are_rejected(self):
        body = (
            b'{"idempotency_key":"idempotency-key-0001",'
            b'"idempotency_key":"idempotency-key-0002",'
            b'"artifact_ref":"sha256:' + b"a" * 64 + b'",'
            b'"artifact_sha256":"' + b"a" * 64 + b'",'
            b'"platform":"Discord","qa_profile":"discord-offline-v1",'
            b'"deadline_seconds":300,"max_attempts":2}'
        )
        response = await self.client.post(
            JOBS_PATH, data=body, headers=self.signed_headers(body)
        )
        self.assertEqual(response.status, 400)
        self.assertEqual(self.enqueued, [])

    async def test_duplicate_auth_header_is_rejected_before_nonce_use(self):
        headers = list(self.signed_headers().items())
        headers.append(("X-Grox-Key-Id", self.key_id))
        response = await self.client.post(
            JOBS_PATH, data=self.body, headers=headers
        )
        self.assertEqual(response.status, 400)
        self.assertEqual(self.consumed, set())
        self.assertEqual(self.enqueued, [])

    async def test_idempotent_existing_job_returns_ok(self):
        async def existing_enqueue(_tenant_id, submission):
            return {
                "job_id": "job-http-001",
                "state": "EXISTING",
                "artifact_sha256": submission.artifact_sha256,
            }

        client = TestClient(TestServer(create_broker_app(
            credential_lookup=self.lookup,
            consume_nonce=self.consume,
            enqueue_job=existing_enqueue,
        )))
        await client.start_server()
        try:
            response = await client.post(
                JOBS_PATH, data=self.body,
                headers=self.signed_headers(nonce="zyxwvutsrqponmlkjihgfedc"),
            )
            self.assertEqual(response.status, 200)
            self.assertEqual((await response.json())["status"], "EXISTING")
        finally:
            await client.close()

    async def test_invalid_enqueue_job_id_is_rejected(self):
        async def invalid_enqueue(_tenant_id, submission):
            return {
                "job_id": "",
                "state": "QUEUED",
                "artifact_sha256": submission.artifact_sha256,
            }

        client = TestClient(TestServer(create_broker_app(
            credential_lookup=self.lookup,
            consume_nonce=self.consume,
            enqueue_job=invalid_enqueue,
        )))
        await client.start_server()
        try:
            response = await client.post(
                JOBS_PATH, data=self.body,
                headers=self.signed_headers(nonce="zyxwvutsrqponmlkjihgfedc"),
            )
            self.assertEqual(response.status, 502)
        finally:
            await client.close()

    async def test_enqueue_exception_is_sanitized(self):
        async def failing_enqueue(_tenant_id, _submission):
            raise RuntimeError("database password must never appear")

        client = TestClient(TestServer(create_broker_app(
            credential_lookup=self.lookup,
            consume_nonce=self.consume,
            enqueue_job=failing_enqueue,
        )))
        await client.start_server()
        try:
            response = await client.post(
                JOBS_PATH, data=self.body, headers=self.signed_headers()
            )
            self.assertEqual(response.status, 503)
            response_text = await response.text()
            self.assertNotIn("database password", response_text)
        finally:
            await client.close()


if __name__ == "__main__":
    unittest.main()
