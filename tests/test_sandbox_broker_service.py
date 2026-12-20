import base64
import json
import unittest
from datetime import datetime, timezone

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from sandbox_broker_auth import _signature_message
from sandbox_broker_protocol import _canonical_json
from sandbox_broker_service import accept_signed_request


NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def request_payload():
    return {
        "schema_version": 1,
        "job_id": "job-service-1",
        "tenant_id": "tenant-service",
        "idempotency_key": "idem-service-1",
        "request_nonce": "nonce-service-1",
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


class FakeStore:
    def __init__(self):
        self.requests = []

    async def accept_request(self, request):
        self.requests.append(request)
        return {"job_id": request["job_id"], "state": "QUEUED"}, True


class BrokerServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.private_key = Ed25519PrivateKey.generate()
        self.public_key = self.private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        self.keys = {"service-key-1": self.public_key}
        self.key_tenants = {"service-key-1": "tenant-service"}
        self.store = FakeStore()

    def signed_envelope(self, request=None):
        payload = request_payload() if request is None else request
        signature = self.private_key.sign(
            _signature_message("service-key-1", _canonical_json(payload))
        )
        return json.dumps({
            "request": payload,
            "key_id": "service-key-1",
            "signature_algorithm": "Ed25519",
            "signature": base64.b64encode(signature).decode("ascii"),
        })

    async def test_authenticated_tenant_is_bound_before_store_acceptance(self):
        result = await accept_signed_request(
            self.signed_envelope(),
            authenticated_tenant_id="tenant-service",
            trusted_keys=self.keys,
            trusted_key_tenants=self.key_tenants,
            store=self.store,
            now=NOW,
        )
        self.assertEqual(result, ({"job_id": "job-service-1", "state": "QUEUED"}, True))
        self.assertEqual(len(self.store.requests), 1)

    async def test_other_tenant_cannot_submit_signed_payload(self):
        with self.assertRaises(ValueError):
            await accept_signed_request(
                self.signed_envelope(),
                authenticated_tenant_id="tenant-other",
                trusted_keys=self.keys,
                trusted_key_tenants=self.key_tenants,
                store=self.store,
                now=NOW,
            )
        self.assertEqual(self.store.requests, [])

    async def test_tenant_scoped_key_cannot_be_used_by_another_tenant(self):
        with self.assertRaises(ValueError):
            await accept_signed_request(
                self.signed_envelope(),
                authenticated_tenant_id="tenant-service",
                trusted_keys=self.keys,
                trusted_key_tenants={"service-key-1": "tenant-other"},
                store=self.store,
                now=NOW,
            )
        self.assertEqual(self.store.requests, [])

    async def test_invalid_signature_never_reaches_store(self):
        envelope = json.loads(self.signed_envelope())
        envelope["request"]["project_digest"] = "d" * 64
        with self.assertRaises(ValueError):
            await accept_signed_request(
                json.dumps(envelope),
                authenticated_tenant_id="tenant-service",
                trusted_keys=self.keys,
                trusted_key_tenants=self.key_tenants,
                store=self.store,
                now=NOW,
            )
        self.assertEqual(self.store.requests, [])

    async def test_service_rejects_store_without_accept_method(self):
        with self.assertRaises(TypeError):
            await accept_signed_request(
                self.signed_envelope(),
                authenticated_tenant_id="tenant-service",
                trusted_keys=self.keys,
                store=object(),
                now=NOW,
            )
        self.assertEqual(self.store.requests, [])


if __name__ == "__main__":
    unittest.main()
