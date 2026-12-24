import unittest

from render_deploy import (
    build_render_image_service_payload,
    render_image_service_matches_request,
    render_environment_matches_fingerprints,
)


IMAGE_DIGEST = "sha256:" + "b" * 64
IMAGE_REF = (
    "ghcr.io/artemworkdesign20260-hue/grox-generated-projects@"
    + IMAGE_DIGEST
)
OWNER_ID = "owner_123"
CREDENTIAL_ID = "rcred_456"


class RenderImagePayloadTests(unittest.TestCase):
    def build(self, **overrides):
        values = {
            "service_name": "grox-order-2001-abcdef",
            "owner_id": OWNER_ID,
            "repository": "artemworkdesign20260-hue/grox-projects",
            "image_ref": IMAGE_REF,
            "registry_credential_id": CREDENTIAL_ID,
            "extra_env": {"DISCORD_TOKEN": "discord-token"},
        }
        values.update(overrides)
        return build_render_image_service_payload(**values)

    def test_builds_image_backed_service_pinned_to_digest(self):
        payload = self.build()
        self.assertEqual(payload["type"], "web_service")
        self.assertEqual(payload["ownerId"], OWNER_ID)
        self.assertEqual(payload["autoDeployTrigger"], "off")
        self.assertEqual(payload["image"], {
            "imagePath": IMAGE_REF,
            "ownerId": OWNER_ID,
            "registryCredentialId": CREDENTIAL_ID,
        })
        self.assertEqual(payload["serviceDetails"]["runtime"], "image")
        self.assertNotIn("envSpecificDetails", payload["serviceDetails"])
        self.assertNotIn("repo", payload)
        self.assertNotIn("branch", payload)
        self.assertNotIn("rootDir", payload)
        self.assertIn({"key": "PORT", "value": "10000"}, payload["envVars"])

    def test_rejects_mutable_tag_or_untrusted_image_namespace(self):
        for image_ref in (
            "ghcr.io/artemworkdesign20260-hue/grox-generated-projects:latest",
            "ghcr.io/attacker/grox-generated-projects@" + IMAGE_DIGEST,
            "ghcr.io/artemworkdesign20260-hue/other@" + IMAGE_DIGEST,
            "ghcr.io/artemworkdesign20260-hue/grox-generated-projects@sha256:xyz",
        ):
            with self.subTest(image_ref=image_ref):
                with self.assertRaises(ValueError):
                    self.build(image_ref=image_ref)

    def test_rejects_missing_or_invalid_registry_credential(self):
        for credential_id in ("", "bad/id", "x" * 129):
            with self.subTest(credential_id=credential_id):
                with self.assertRaises(ValueError):
                    self.build(registry_credential_id=credential_id)

    def test_rejects_invalid_or_disallowed_environment(self):
        with self.assertRaises(ValueError):
            self.build(extra_env={"DISCORD_TOKEN": ""})
        with self.assertRaises(ValueError):
            self.build(extra_env={
                "DISCORD_TOKEN": "discord-token",
                "UNSAFE": "value",
            })

    def test_builds_bot2_environment_only_when_valid(self):
        payload = self.build(
            is_bot2_service=True,
            extra_env={
                "DISCORD_TOKEN": "discord-token",
                "BOT2_MODE": "1",
                "BOT2_MIN_GUILD_MEMBERS": "500",
                "DATABASE_URL": "postgresql://user:pass@db.example/neondb",
            },
        )
        self.assertEqual(payload["serviceDetails"]["healthCheckPath"], "/health")
        self.assertIn(
            {"key": "BOT2_MODE", "value": "1"},
            payload["envVars"],
        )

    def test_environment_recovery_requires_exact_names_and_value_hashes(self):
        import hashlib

        expected = {
            "PORT": hashlib.sha256(b"10000").hexdigest(),
            "DISCORD_TOKEN": hashlib.sha256(b"secret-token").hexdigest(),
        }
        actual = [
            {"envVar": {"key": "PORT", "value": "10000"}, "cursor": "a"},
            {"envVar": {"key": "DISCORD_TOKEN", "value": "secret-token"}, "cursor": "b"},
        ]
        self.assertTrue(render_environment_matches_fingerprints(actual, expected))
        self.assertFalse(render_environment_matches_fingerprints(actual[:1], expected))
        self.assertFalse(render_environment_matches_fingerprints(
            actual + [{"envVar": {"key": "UNEXPECTED", "value": "x"}}], expected
        ))
        self.assertFalse(render_environment_matches_fingerprints(
            [
                actual[0],
                {"envVar": {"key": "DISCORD_TOKEN", "value": "wrong"}},
            ],
            expected,
        ))
        self.assertFalse(render_environment_matches_fingerprints(actual + [actual[0]], expected))

    def test_startup_recovery_requires_exact_persisted_environment_hashes(self):
        import hashlib
        from render_deploy import render_environment_fingerprints_from_order

        token_hash = hashlib.sha256(b"token").hexdigest()
        stored = {
            "DISCORD_TOKEN": token_hash,
            "GROQ_API_KEY": hashlib.sha256(b"groq").hexdigest(),
        }
        expected = {
            **stored,
            "PORT": hashlib.sha256(b"10000").hexdigest(),
        }
        self.assertEqual(
            render_environment_fingerprints_from_order(
                {"render_environment_fingerprints": stored},
                expected_token_fingerprint=token_hash,
            ),
            expected,
        )
        self.assertIsNone(render_environment_fingerprints_from_order(
            {}, expected_token_fingerprint=token_hash
        ))
        self.assertIsNone(render_environment_fingerprints_from_order(
            {"render_environment_fingerprints": stored},
            expected_token_fingerprint="f" * 64,
        ))
        self.assertIsNone(render_environment_fingerprints_from_order(
            {"render_environment_fingerprints": {
                **stored, "PORT": expected["PORT"]
            }},
            expected_token_fingerprint=token_hash,
        ))
        self.assertIsNone(render_environment_fingerprints_from_order(
            {"render_environment_fingerprints": {
                **stored, "DISCORD_TOKEN": "not-a-hash"
            }},
            expected_token_fingerprint=token_hash,
        ))
        self.assertIsNone(render_environment_fingerprints_from_order(
            {"render_environment_fingerprints": {
                **stored, "UNSAFE KEY": "a" * 64
            }},
            expected_token_fingerprint=token_hash,
        ))

    def test_environment_recovery_rejects_malformed_api_payload(self):
        self.assertFalse(render_environment_matches_fingerprints(None, {"PORT": "a" * 64}))
        self.assertFalse(render_environment_matches_fingerprints(
            [{"key": "PORT", "value": "10000"}], {"PORT": "a" * 64}
        ))
        self.assertFalse(render_environment_matches_fingerprints(
            [{"envVar": {"key": "PORT", "value": "10000"}}], {}
        ))

    def test_recovery_requires_exact_image_and_credential(self):
        service = {
            "id": "srv-123",
            "name": "grox-order-2001-abcdef",
            "ownerId": OWNER_ID,
            "type": "web_service",
            "imagePath": IMAGE_REF,
            "registryCredential": {"id": CREDENTIAL_ID, "name": "Grox GHCR"},
            "autoDeployTrigger": "off",
            "serviceDetails": {
                "runtime": "image",
                "plan": "free",
                "region": "frankfurt",
                "healthCheckPath": "/",
            },
        }
        expected = {
            "service_name": service["name"],
            "owner_id": OWNER_ID,
            "image_ref": IMAGE_REF,
            "registry_credential_id": CREDENTIAL_ID,
        }
        self.assertTrue(render_image_service_matches_request(service, **expected))
        self.assertFalse(render_image_service_matches_request(
            service, **{**expected, "image_ref": IMAGE_REF + "x"}
        ))
        self.assertFalse(render_image_service_matches_request(
            service, **{**expected, "registry_credential_id": "other"}
        ))
        for field, value in (
            ("plan", "starter"),
            ("region", "oregon"),
            ("health_check_path", "/health"),
            ("auto_deploy_trigger", "commit"),
        ):
            with self.subTest(field=field):
                self.assertFalse(render_image_service_matches_request(
                    service, **{**expected, field: value}
                ))


if __name__ == "__main__":
    unittest.main()
