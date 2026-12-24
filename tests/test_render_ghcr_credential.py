import unittest

from render_deploy import select_render_ghcr_credential_id


class RenderGhcrCredentialTests(unittest.TestCase):
    def test_selects_exact_github_registry_credential(self):
        credentials = [
            {"id": "cred-1", "name": "Other", "registry": "GITHUB", "username": "artemworkdesign20260-hue"},
            {"id": "cred-2", "name": "Grox GHCR", "registry": "GITHUB", "username": "artemworkdesign20260-hue"},
            {"id": "cred-3", "name": "Grox GHCR", "registry": "DOCKER", "username": "artemworkdesign20260-hue"},
        ]
        self.assertEqual(
            select_render_ghcr_credential_id(
                credentials,
                expected_username="artemworkdesign20260-hue",
            ),
            "cred-2",
        )

    def test_rejects_missing_ambiguous_or_wrong_username_credentials(self):
        cases = [
            [],
            [
                {"id": "one", "name": "Grox GHCR", "registry": "GITHUB", "username": "user"},
                {"id": "two", "name": "Grox GHCR", "registry": "GITHUB", "username": "user"},
            ],
            [{"id": "one", "name": "Grox GHCR", "registry": "GITHUB", "username": "someone-else"}],
            [{"id": "one", "name": "Grox GHCR", "registry": "GITHUB", "username": None}],
            [{"id": "one", "name": "Grox GHCR", "registry": "GITHUB", "username": 123}],
            [{"id": "one", "name": "Grox GHCR", "registry": "DOCKER", "username": "user"}],
        ]
        for credentials in cases:
            with self.subTest(credentials=credentials):
                with self.assertRaises(ValueError):
                    select_render_ghcr_credential_id(
                        credentials,
                        expected_username="user",
                    )


if __name__ == "__main__":
    unittest.main()
