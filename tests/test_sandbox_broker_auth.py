import base64
import json
import unittest
from datetime import datetime, timezone

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from sandbox_broker_auth import (
    SandboxRequestAuthError,
    _signature_message,
    verify_signed_job_request,
)
from sandbox_broker_protocol import _canonical_json


NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def valid_request():
    return {
        "schema_version": 1,
        "job_id": "job-auth-1",
        "tenant_id": "tenant-1",
        "idempotency_key": "idem-auth-1",
        "request_nonce": "nonce-auth-1",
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


class SandboxBrokerAuthTests(unittest.TestCase):
    def setUp(self):
        self.private_key = Ed25519PrivateKey.generate()
        self.public_key = self.private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        self.keys = {"broker-client-key-1": self.public_key}
        self.key_tenants = {"broker-client-key-1": "tenant-1"}

    def envelope(self, request=None):
        payload = valid_request() if request is None else request
        signature = self.private_key.sign(
            _signature_message("broker-client-key-1", _canonical_json(payload))
        )
        return json.dumps({
            "request": payload,
            "key_id": "broker-client-key-1",
            "signature_algorithm": "Ed25519",
            "signature": base64.b64encode(signature).decode("ascii"),
        })

    def verify(self, raw):
        return verify_signed_job_request(
            raw,
            trusted_keys=self.keys,
            trusted_key_tenants=self.key_tenants,
            expected_tenant_id="tenant-1",
            now=NOW,
        )

    def test_valid_signed_request_is_authenticated_and_validated(self):
        result = self.verify(self.envelope())
        self.assertEqual(result["job_id"], "job-auth-1")
        self.assertEqual(len(result["request_fingerprint"]), 64)

    def test_signing_key_cannot_be_used_for_another_authenticated_tenant(self):
        raw = self.envelope()
        with self.assertRaises(SandboxRequestAuthError):
            verify_signed_job_request(
                raw,
                trusted_keys=self.keys,
                trusted_key_tenants={"broker-client-key-1": "tenant-2"},
                expected_tenant_id="tenant-1",
                now=NOW,
            )

    def test_unregistered_key_tenant_is_rejected(self):
        with self.assertRaises(SandboxRequestAuthError):
            verify_signed_job_request(
                self.envelope(),
                trusted_keys=self.keys,
                trusted_key_tenants={},
                expected_tenant_id="tenant-1",
                now=NOW,
            )

    def test_signed_request_cannot_claim_another_tenant(self):
        request = valid_request()
        request["tenant_id"] = "tenant-2"
        with self.assertRaises(SandboxRequestAuthError):
            self.verify(self.envelope(request))

    def test_authenticated_tenant_must_be_explicit_and_valid(self):
        raw = self.envelope()
        with self.assertRaises(TypeError):
            verify_signed_job_request(
                raw,
                trusted_keys=self.keys,
                trusted_key_tenants=self.key_tenants,
                now=NOW,
            )
        with self.assertRaises(SandboxRequestAuthError):
            verify_signed_job_request(
                raw,
                trusted_keys=self.keys,
                trusted_key_tenants=self.key_tenants,
                expected_tenant_id="bad tenant",
                now=NOW,
            )

    def test_tampered_request_is_rejected(self):
        envelope = json.loads(self.envelope())
        envelope["request"]["tenant_id"] = "other-tenant"
        with self.assertRaises(SandboxRequestAuthError):
            self.verify(json.dumps(envelope))

    def test_unknown_key_is_rejected(self):
        envelope = json.loads(self.envelope())
        envelope["key_id"] = "unknown-key"
        with self.assertRaises(SandboxRequestAuthError):
            self.verify(json.dumps(envelope))

    def test_unsafe_signing_key_id_is_rejected(self):
        envelope = json.loads(self.envelope())
        envelope["key_id"] = "key-id\\nforged"
        with self.assertRaises(SandboxRequestAuthError):
            self.verify(json.dumps(envelope))

    def test_signature_cannot_be_relabelled_with_another_trusted_key_id(self):
        self.keys["alias-key"] = self.public_key
        self.key_tenants["alias-key"] = "tenant-1"
        envelope = json.loads(self.envelope())
        envelope["key_id"] = "alias-key"
        with self.assertRaises(SandboxRequestAuthError):
            self.verify(json.dumps(envelope))

    def test_wrong_signature_algorithm_is_rejected(self):
        envelope = json.loads(self.envelope())
        envelope["signature_algorithm"] = "none"
        with self.assertRaises(SandboxRequestAuthError):
            self.verify(json.dumps(envelope))

    def test_malformed_signature_is_rejected(self):
        envelope = json.loads(self.envelope())
        envelope["signature"] = "not-base64!"
        with self.assertRaises(SandboxRequestAuthError):
            self.verify(json.dumps(envelope))

    def test_duplicate_envelope_keys_are_rejected(self):
        raw = self.envelope()
        raw = raw[:-1] + ',"key_id":"second-key"}'
        with self.assertRaises(SandboxRequestAuthError):
            self.verify(raw)

    def test_extra_envelope_fields_are_rejected(self):
        envelope = json.loads(self.envelope())
        envelope["unsigned_metadata"] = "not signed"
        with self.assertRaises(SandboxRequestAuthError):
            self.verify(json.dumps(envelope))

    def test_signed_but_policy_invalid_request_is_rejected(self):
        request = valid_request()
        request["bundle_size_bytes"] = True
        with self.assertRaises(SandboxRequestAuthError):
            self.verify(self.envelope(request))

    def test_non_object_request_is_rejected(self):
        envelope = json.loads(self.envelope())
        envelope["request"] = []
        with self.assertRaises(SandboxRequestAuthError):
            self.verify(json.dumps(envelope))

    def test_oversized_envelope_is_rejected(self):
        with self.assertRaises(SandboxRequestAuthError):
            self.verify(" " * 17000)

    def test_signature_is_independent_of_json_key_order(self):
        request = valid_request()
        raw = self.envelope(request)
        reordered = dict(reversed(list(request.items())))
        envelope = json.loads(raw)
        envelope["request"] = reordered
        result = self.verify(json.dumps(envelope))
        self.assertEqual(result["job_id"], "job-auth-1")


if __name__ == "__main__":
    unittest.main()
