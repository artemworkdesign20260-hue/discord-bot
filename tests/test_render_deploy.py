import unittest

from render_deploy import build_render_service_payload, normalize_render_service_response, normalize_discord_token, requires_groq_api_key, validate_bot2_storage


class RenderCreationOutcomeTests(unittest.TestCase):
    def test_definitive_client_errors_are_not_ambiguous(self):
        from render_deploy import render_creation_outcome_uncertain
        for status in (400, 401, 402, 403, 404, 406, 422):
            with self.subTest(status=status):
                self.assertFalse(render_creation_outcome_uncertain(status))

    def test_timeout_rate_limit_and_server_errors_are_ambiguous(self):
        from render_deploy import render_creation_outcome_uncertain
        for status in (408, 409, 429, 500, 502, 503):
            with self.subTest(status=status):
                self.assertTrue(render_creation_outcome_uncertain(status))

    def test_creation_error_preserves_certainty_flag(self):
        from render_deploy import RenderServiceCreationError
        definitive = RenderServiceCreationError("rejected", creation_uncertain=False)
        ambiguous = RenderServiceCreationError("timeout", creation_uncertain=True)
        self.assertFalse(definitive.creation_uncertain)
        self.assertTrue(ambiguous.creation_uncertain)


class RenderPayloadTests(unittest.TestCase):
    def valid_args(self):
        return {
            "service_name": "grox-order-1001-ab12cd",
            "owner_id": "owner_123",
            "repo": "owner/grox-projects",
            "branch": "main",
            "root_dir": "generated_projects/order_1001_ab12cd",
            "extra_env": {"DISCORD_TOKEN": "unique-discord-token"},
        }


    def bot2_args(self):
        args = self.valid_args()
        args["is_bot2_service"] = True
        args["extra_env"].update({
            "BOT2_MODE": "1",
            "BOT2_MIN_GUILD_MEMBERS": "500",
            "DATABASE_URL": "postgresql://user:password@example/db",
        })
        return args


    def test_normalizes_whitespace_around_discord_token(self):
        self.assertEqual(normalize_discord_token("  token-value  "), "token-value")

    def test_empty_or_whitespace_discord_token_is_missing(self):
        self.assertIsNone(normalize_discord_token(None))
        self.assertIsNone(normalize_discord_token(""))
        self.assertIsNone(normalize_discord_token("   "))

    def test_rejects_non_string_discord_token(self):
        with self.assertRaises(TypeError):
            normalize_discord_token(123)

    def test_payload_trims_discord_token_before_sending_to_render(self):
        args = self.valid_args()
        args["extra_env"]["DISCORD_TOKEN"] = "  unique-discord-token  "
        payload = build_render_service_payload(**args)
        token_env = next(item for item in payload["envVars"] if item["key"] == "DISCORD_TOKEN")
        self.assertEqual(token_env["value"], "unique-discord-token")

    def test_payload_rejects_whitespace_only_discord_token(self):
        args = self.valid_args()
        args["extra_env"]["DISCORD_TOKEN"] = "   "
        with self.assertRaises(ValueError):
            build_render_service_payload(**args)

    def test_bot2_payload_trims_database_url_before_sending_to_render(self):
        args = self.bot2_args()
        args["extra_env"]["DATABASE_URL"] = "  postgresql://user:password@example/db  "
        payload = build_render_service_payload(**args)
        database_env = next(item for item in payload["envVars"] if item["key"] == "DATABASE_URL")
        self.assertEqual(database_env["value"], "postgresql://user:password@example/db")

    def test_builds_expected_python_web_service_payload(self):
        payload = build_render_service_payload(**self.valid_args())
        self.assertEqual(payload["type"], "web_service")
        self.assertEqual(payload["repo"], "https://github.com/owner/grox-projects.git")
        self.assertEqual(payload["branch"], "main")
        self.assertEqual(payload["rootDir"], "generated_projects/order_1001_ab12cd")
        self.assertEqual(payload["serviceDetails"]["healthCheckPath"], "/")
        self.assertEqual(payload["serviceDetails"]["envSpecificDetails"]["startCommand"], "python main.py")
        self.assertEqual(payload["envVars"], [
            {"key": "PORT", "value": "10000"},
            {"key": "DISCORD_TOKEN", "value": "unique-discord-token"},
        ])

    def test_bot2_uses_health_path(self):
        args = self.bot2_args()
        self.assertEqual(build_render_service_payload(**args)["serviceDetails"]["healthCheckPath"], "/health")

    def test_bot2_requires_dedicated_database_url_in_payload(self):
        args = self.bot2_args()
        args["extra_env"].pop("DATABASE_URL")
        with self.assertRaises(ValueError):
            build_render_service_payload(**args)

    def test_bot2_storage_validation_requires_persistent_database(self):
        with self.assertRaises(ValueError):
            validate_bot2_storage(True, None)
        with self.assertRaises(ValueError):
            validate_bot2_storage(True, "   ")
        validate_bot2_storage(True, "postgresql://user:password@example/db")

    def test_bot2_storage_rejects_non_postgresql_urls(self):
        for value in ("sqlite:///tmp/bot2.db", "mysql://user:password@example/db", "postgresql://example.com"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    validate_bot2_storage(True, value)

    def test_render_payload_rejects_non_postgresql_bot2_database(self):
        args = self.bot2_args()
        args["extra_env"]["DATABASE_URL"] = "sqlite:///tmp/bot2.db"
        with self.assertRaises(ValueError):
            build_render_service_payload(**args)

    def test_rejects_bot2_environment_for_regular_discord_bot(self):
        for key, value in (
            ("BOT2_MODE", "1"),
            ("BOT2_MIN_GUILD_MEMBERS", "500"),
            ("DATABASE_URL", "postgresql://user:password@example/db"),
        ):
            with self.subTest(key=key):
                args = self.valid_args()
                args["extra_env"][key] = value
                with self.assertRaises(ValueError):
                    build_render_service_payload(**args)

    def test_bot2_requires_explicit_mode_and_valid_member_threshold(self):
        args = self.bot2_args()
        args["extra_env"].pop("BOT2_MODE")
        with self.assertRaises(ValueError):
            build_render_service_payload(**args)

        args = self.bot2_args()
        args["extra_env"]["BOT2_MIN_GUILD_MEMBERS"] = "500; DROP TABLE"
        with self.assertRaises(ValueError):
            build_render_service_payload(**args)

    def test_other_discord_bots_do_not_require_database(self):
        validate_bot2_storage(False, None)

    def test_rejects_parent_path(self):
        args = self.valid_args()
        args["root_dir"] = "../outside"
        with self.assertRaises(ValueError):
            build_render_service_payload(**args)

    def test_rejects_absolute_path(self):
        args = self.valid_args()
        args["root_dir"] = "/etc"
        with self.assertRaises(ValueError):
            build_render_service_payload(**args)

    def test_rejects_dot_only_root_path(self):
        args = self.valid_args()
        args["root_dir"] = "."
        with self.assertRaises(ValueError):
            build_render_service_payload(**args)

    def test_rejects_unapproved_environment_variable(self):
        args = self.valid_args()
        args["extra_env"]["GITHUB_TOKEN"] = "must-not-pass"
        with self.assertRaises(ValueError):
            build_render_service_payload(**args)

    def test_requires_discord_token(self):
        args = self.valid_args()
        args["extra_env"] = {}
        with self.assertRaises(ValueError):
            build_render_service_payload(**args)


    def test_requires_groq_key_when_python_reads_it(self):
        self.assertTrue(requires_groq_api_key({"main.py": 'import os\nkey = os.getenv("GROQ_API_KEY")'}))

    def test_requires_groq_key_when_python_reads_it_through_environ_get(self):
        self.assertTrue(requires_groq_api_key({
            "main.py": 'import os\nkey = os.environ.get("GROQ_API_KEY")'
        }))

    def test_requires_groq_key_when_python_reads_it_through_environ_subscript(self):
        self.assertTrue(requires_groq_api_key({
            "main.py": 'import os\nkey = os.environ["GROQ_API_KEY"]'
        }))

    def test_supports_aliased_os_and_imported_getenv(self):
        self.assertTrue(requires_groq_api_key({
            "main.py": (
                'import os as operating_system\n'
                'key = operating_system.getenv("GROQ_API_KEY")'
            )
        }))
        self.assertTrue(requires_groq_api_key({
            "main.py": (
                'from os import getenv as read_env\n'
                'key = read_env("GROQ_API_KEY")'
            )
        }))

    def test_detects_groq_key_reads_through_constant_aliases(self):
        self.assertTrue(requires_groq_api_key({
            "main.py": (
                "import os\n"
                "KEY_NAME = 'GROQ_API_KEY'\n"
                "key = os.getenv(KEY_NAME)\n"
            )
        }))
        self.assertTrue(requires_groq_api_key({
            "main.py": (
                "from os import environ as env\n"
                "KEY_NAME: str = 'GROQ_API_KEY'\n"
                "key = env.get(KEY_NAME)\n"
            )
        }))
        self.assertTrue(requires_groq_api_key({
            "main.py": (
                "import os as runtime\n"
                "KEY_NAME = 'GROQ_API_KEY'\n"
                "key = runtime.environ[KEY_NAME]\n"
            )
        }))

    def test_does_not_require_groq_key_for_readme_mention(self):
        self.assertFalse(requires_groq_api_key({"README.md": "Set GROQ_API_KEY if needed"}))

    def test_does_not_require_groq_key_for_comment(self):
        self.assertFalse(requires_groq_api_key({"main.py": '# GROQ_API_KEY\nprint("hello")'}))

    def test_rejects_non_string_environment_values(self):
        args = self.valid_args()
        args["extra_env"]["BOT2_MODE"] = 1
        with self.assertRaises(ValueError):
            build_render_service_payload(**args)


class RenderResponseTests(unittest.TestCase):
    def test_normalizes_service_details_url(self):
        result = normalize_render_service_response(
            {"service": {"id": "srv_123", "name": "grox-order", "serviceDetails": {"url": "https://example.onrender.com/"}}},
            "fallback-name",
        )
        self.assertEqual(result, {"id": "srv_123", "url": "https://example.onrender.com", "name": "grox-order"})

    def test_accepts_top_level_url(self):
        result = normalize_render_service_response(
            {"id": "srv_123", "url": "https://example.onrender.com"},
            "fallback-name",
        )
        self.assertEqual(result["url"], "https://example.onrender.com")

    def test_rejects_missing_service_id(self):
        with self.assertRaises(RuntimeError):
            normalize_render_service_response({"url": "https://example.onrender.com"}, "name")

    def test_rejects_invalid_service_url(self):
        with self.assertRaises(RuntimeError):
            normalize_render_service_response(
                {"id": "srv_123", "url": "http://example.com"}, "name"
            )




class RenderReconciliationMatchingTests(unittest.TestCase):
    def setUp(self):
        from render_deploy import find_matching_render_service
        self.find = find_matching_render_service
        self.service = {
            "id": "srv-example",
            "type": "web_service",
            "name": "grox-order-2001-ab12cd",
            "repo": "https://github.com/example/grox-projects",
            "branch": "generated-projects/order_2001_ab12cd",
            "rootDir": "generated_projects/order_2001_ab12cd",
            "serviceDetails": {"url": "https://grox-order-2001-ab12cd.onrender.com"},
        }
        self.expected = {
            "service_name": "grox-order-2001-ab12cd",
            "repo": "example/grox-projects",
            "branch": "generated-projects/order_2001_ab12cd",
            "root_dir": "generated_projects/order_2001_ab12cd",
        }

    def test_exact_service_match(self):
        self.assertEqual(self.find([self.service], **self.expected), {
            "id": "srv-example",
            "url": "https://grox-order-2001-ab12cd.onrender.com",
        })

    def test_accepts_render_api_service_envelope_and_git_suffix(self):
        wrapped = {"cursor": "cursor-value", "service": {
            **self.service,
            "repo": "https://github.com/example/grox-projects.git",
        }}
        self.assertEqual(self.find([wrapped], **self.expected)["id"], "srv-example")

    def test_refuses_mismatch_in_each_identity_field(self):
        for field, value in (
            ("name", "different-name"),
            ("repo", "https://github.com/other/repo"),
            ("branch", "main"),
            ("rootDir", "another/path"),
            ("type", "static_site"),
        ):
            with self.subTest(field=field):
                altered = {**self.service, field: value}
                self.assertIsNone(self.find([altered], **self.expected))

    def test_refuses_duplicate_exact_matches(self):
        self.assertIsNone(self.find(
            [self.service, {**self.service, "id": "srv-duplicate"}],
            **self.expected,
        ))

    def test_refuses_incomplete_or_invalid_service_records(self):
        incomplete = {**self.service, "serviceDetails": {}}
        self.assertIsNone(self.find([incomplete], **self.expected))
        self.assertIsNone(self.find(None, **self.expected))
        self.assertIsNone(self.find([None, "bad"], **self.expected))

if __name__ == "__main__":
    unittest.main()
