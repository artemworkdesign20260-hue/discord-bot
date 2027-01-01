import unittest

from sandbox_broker_auth import (
    BrokerAuthHeaders,
    BrokerAuthenticationUnavailable,
    authenticate_broker_request,
    canonical_request,
    sign_request,
)


class SandboxBrokerAuthTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.secret = b"s" * 32
        self.key_id = "broker-key-001"
        self.tenant_id = "tenant-verified-001"
        self.method = "POST"
        self.path = "/v1/qa/jobs"
        self.timestamp = "1800000000"
        self.nonce = "abcdefghijklmnopqrstuv"
        self.body = b'{"artifact_sha256":"' + b"a" * 64 + b'"}'
        self.headers = BrokerAuthHeaders(
            key_id=self.key_id,
            timestamp=self.timestamp,
            nonce=self.nonce,
            signature=sign_request(
                self.secret, self.method, self.path,
                self.timestamp, self.nonce, self.body,
            ),
        )

    async def authenticate(self, headers=None, **kwargs):
        used = set()

        async def lookup(key_id):
            self.assertEqual(key_id, self.key_id)
            return self.secret, self.tenant_id, 7

        async def consume(key_id, nonce, credential_version, expires_at):
            self.assertEqual(key_id, self.key_id)
            self.assertEqual(credential_version, 7)
            self.assertEqual(expires_at, int(self.timestamp) + 600)
            marker = (key_id, nonce)
            if marker in used:
                return False
            used.add(marker)
            return True

        return await authenticate_broker_request(
            headers or self.headers,
            method=kwargs.get("method", self.method),
            path=kwargs.get("path", self.path),
            body=kwargs.get("body", self.body),
            credential_lookup=lookup,
            consume_nonce=consume,
            now=int(self.timestamp),
        )

    async def test_valid_request_resolves_tenant_from_server_credential(self):
        principal = await self.authenticate()
        self.assertEqual(principal.key_id, self.key_id)
        self.assertEqual(principal.tenant_id, self.tenant_id)

    async def test_body_tenant_field_cannot_override_authenticated_tenant(self):
        body = b'{"tenant_id":"attacker-selected-tenant"}'
        headers = BrokerAuthHeaders(
            self.key_id, self.timestamp, self.nonce,
            sign_request(self.secret, self.method, self.path,
                         self.timestamp, self.nonce, body),
        )
        principal = await self.authenticate(headers, body=body)
        self.assertEqual(principal.tenant_id, self.tenant_id)

    async def test_modified_body_method_or_path_invalidates_signature(self):
        for kwargs in (
            {"body": self.body + b" "},
            {"method": "PUT"},
            {"path": "/v1/other"},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesRegex(ValueError, "signature verification"):
                    await self.authenticate(**kwargs)

    async def test_stale_timestamp_is_rejected_before_credential_lookup(self):
        headers = BrokerAuthHeaders(
            self.key_id, "1799999000", self.nonce, self.headers.signature
        )
        with self.assertRaisesRegex(ValueError, "outside the allowed window"):
            await self.authenticate(headers)

    async def test_invalid_signature_is_rejected(self):
        headers = BrokerAuthHeaders(
            self.key_id, self.timestamp, self.nonce, "v1=" + "0" * 64
        )
        with self.assertRaisesRegex(ValueError, "signature verification"):
            await self.authenticate(headers)

    async def test_unknown_credential_is_rejected(self):
        async def missing(_key_id):
            return None

        async def consume(*_args):
            self.fail("Nonce must not be consumed for unknown credentials.")

        with self.assertRaisesRegex(ValueError, "credentials are invalid"):
            await authenticate_broker_request(
                self.headers, method=self.method, path=self.path, body=self.body,
                credential_lookup=missing, consume_nonce=consume,
                now=int(self.timestamp),
            )

    async def test_nonce_store_failure_fails_closed_without_principal(self):
        async def lookup(_key_id):
            return self.secret, self.tenant_id, 7

        async def unavailable(*_args):
            raise RuntimeError("nonce store unavailable")

        with self.assertRaisesRegex(
            BrokerAuthenticationUnavailable, "dependency is unavailable"
        ) as raised:
            await authenticate_broker_request(
                self.headers, method=self.method, path=self.path, body=self.body,
                credential_lookup=lookup, consume_nonce=unavailable,
                now=int(self.timestamp),
            )
        self.assertIsNone(raised.exception.__cause__)

    async def test_credential_lookup_failure_is_sanitized(self):
        async def unavailable(_key_id):
            raise RuntimeError("database password leaked in exception")

        async def consume(*_args):
            self.fail("Nonce must not be consumed if credential lookup fails.")

        with self.assertRaisesRegex(
            BrokerAuthenticationUnavailable, "dependency is unavailable"
        ) as raised:
            await authenticate_broker_request(
                self.headers, method=self.method, path=self.path, body=self.body,
                credential_lookup=unavailable, consume_nonce=consume,
                now=int(self.timestamp),
            )
        self.assertNotIn("database password", str(raised.exception))
        self.assertIsNone(raised.exception.__cause__)

    async def test_invalid_credential_record_never_consumes_nonce(self):
        async def malformed(_key_id):
            return b"short", self.tenant_id, 7

        async def consume(*_args):
            self.fail("Nonce must not be consumed for malformed credentials.")

        with self.assertRaisesRegex(ValueError, "credential record is invalid"):
            await authenticate_broker_request(
                self.headers, method=self.method, path=self.path, body=self.body,
                credential_lookup=malformed, consume_nonce=consume,
                now=int(self.timestamp),
            )

    async def test_invalid_credential_version_never_consumes_nonce(self):
        async def malformed(_key_id):
            return self.secret, self.tenant_id, True

        async def consume(*_args):
            self.fail("Nonce must not be consumed for an invalid credential version.")

        with self.assertRaisesRegex(ValueError, "credential record is invalid"):
            await authenticate_broker_request(
                self.headers, method=self.method, path=self.path, body=self.body,
                credential_lookup=malformed, consume_nonce=consume,
                now=int(self.timestamp),
            )

    async def test_nonce_replay_is_rejected(self):
        used = set()

        async def lookup(_key_id):
            return self.secret, self.tenant_id, 7

        async def consume(key_id, nonce, _credential_version, _expires_at):
            marker = (key_id, nonce)
            if marker in used:
                return False
            used.add(marker)
            return True

        kwargs = dict(
            method=self.method, path=self.path, body=self.body,
            credential_lookup=lookup, consume_nonce=consume,
            now=int(self.timestamp),
        )
        await authenticate_broker_request(self.headers, **kwargs)
        with self.assertRaisesRegex(ValueError, "already used"):
            await authenticate_broker_request(self.headers, **kwargs)

    async def test_body_size_limit_is_enforced(self):
        with self.assertRaisesRegex(ValueError, "too large"):
            canonical_request(
                self.method, self.path, self.timestamp, self.nonce,
                b"x" * (64 * 1024 + 1),
            )

    async def test_invalid_path_and_nonce_are_rejected(self):
        for path in ("//evil", "/bad path", "/bad\npath"):
            with self.subTest(path=path):
                with self.assertRaisesRegex(ValueError, "path is invalid"):
                    canonical_request(
                        self.method, path, self.timestamp, self.nonce, self.body
                    )
        with self.assertRaisesRegex(ValueError, "nonce is invalid"):
            canonical_request(
                self.method, self.path, self.timestamp, "short", self.body
            )


if __name__ == "__main__":
    unittest.main()
