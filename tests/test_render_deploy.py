import unittest

from render_deploy import build_render_service_payload, normalize_render_service_response, normalize_discord_token, requires_groq_api_key, requires_zai_api_key, validate_bot2_storage, validate_dedicated_provider_key


class Bot2DatabaseIsolationTests(unittest.TestCase):
    def test_rejects_same_grox_database_even_with_different_query_parameters(self):
        grox_url = "postgresql://grox:secret@db.example:5432/grox?sslmode=require"
        bot2_url = "postgres://grox:secret@db.example/grox?application_name=bot2"
        with self.assertRaisesRegex(ValueError, "must not point to Grox"):
            validate_bot2_storage(True, bot2_url, grox_url)

    def test_rejects_same_database_even_with_different_database_user(self):
        grox_url = "postgresql://grox_owner:one@db.example:5432/grox"
        bot2_url = "postgresql://bot2_user:two@db.example:5432/grox"
        with self.assertRaisesRegex(ValueError, "must not point to Grox"):
            validate_bot2_storage(True, bot2_url, grox_url)

    def test_accepts_a_distinct_bot2_database(self):
        validate_bot2_storage(
            True,
            "postgresql://bot2:secret@db.example:5432/bot2",
            "postgresql://grox:secret@db.example:5432/grox",
        )

    def test_non_bot2_service_does_not_need_database_url(self):
        validate_bot2_storage(False, None, "postgresql://grox:secret@db.example/grox")


class DedicatedProviderCredentialTests(unittest.TestCase):
    def test_rejects_reusing_grox_provider_key(self):
        for value in ("same-key", " same-key "):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    validate_dedicated_provider_key(value, "same-key", "ZAI_API_KEY")

    def test_accepts_a_distinct_dedicated_provider_key(self):
        self.assertEqual(
            validate_dedicated_provider_key(" dedicated-key ", "grox-key", "GROQ_API_KEY"),
            "dedicated-key",
        )

    def test_accepts_dedicated_key_when_grox_provider_key_is_unset(self):
        self.assertEqual(
            validate_dedicated_provider_key("dedicated-key", None, "ZAI_API_KEY"),
            "dedicated-key",
        )


class RenderCreationOutcomeTests(unittest.TestCase):
    def test_permanent_render_api_errors_should_not_be_retried_by_polling(self):
        from render_deploy import is_permanent_render_api_error
        for status in (400, 401, 403, 404, 422):
            with self.subTest(status=status):
                self.assertTrue(is_permanent_render_api_error(status))
        for status in (200, 408, 429, 500, 503):
            with self.subTest(status=status):
                self.assertFalse(is_permanent_render_api_error(status))

    def test_definitive_client_errors_are_not_ambiguous(self):
        from render_deploy import render_creation_outcome_uncertain
        for status in (400, 401, 403, 404, 422):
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
            "branch": "generated-projects/order_1001_ab12cd",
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
        self.assertEqual(payload["branch"], "generated-projects/order_1001_ab12cd")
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

    def test_rejects_git_metadata_root_path(self):
        for root in (
            "generated_projects/.git/order_1001_ab12cd",
            "generated_projects/order_1001_ab12cd/.GIT",
        ):
            with self.subTest(root=root):
                args = self.valid_args()
                args["root_dir"] = root
                with self.assertRaisesRegex(ValueError, "захищений"):
                    build_render_service_payload(**args)

    def test_rejects_render_branch_for_another_generated_project(self):
        args = self.valid_args()
        args["branch"] = "generated-projects/order_1002_cdef12"
        with self.assertRaisesRegex(ValueError, "не відповідає"):
            build_render_service_payload(**args)

    def test_rejects_render_root_outside_generated_projects(self):
        for root in (
            "main.py",
            "other_projects/order_1001_ab12cd",
            "generated_projects/nested/order_1001_ab12cd",
        ):
            with self.subTest(root=root):
                args = self.valid_args()
                args["root_dir"] = root
                with self.assertRaises(ValueError):
                    build_render_service_payload(**args)

    def test_rejects_unscoped_or_malformed_render_branch(self):
        for branch in (
            "main",
            "generated-projects/../order_1001_ab12cd",
            "generated-projects//order_1001_ab12cd",
            "generated-projects/-order_1001_ab12cd",
        ):
            with self.subTest(branch=branch):
                args = self.valid_args()
                args["branch"] = branch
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

    def test_rejects_all_grox_and_infrastructure_credentials_from_generated_services(self):
        protected_names = (
            "GROX_BUILDER_DISCORD_TOKEN",
            "BUILDER_DISCORD_TOKEN",
            "GROX_BUILDER_GROQ_API_KEY",
            "GROX_BUILDER_ZAI_API_KEY",
            "GROX_DATABASE_URL",
            "BOT2_DATABASE_URL",
            "RENDER_API_KEY",
            "VERCEL_TOKEN",
            "GITHUB_TOKEN",
        )
        for name in protected_names:
            with self.subTest(name=name):
                args = self.valid_args()
                args["extra_env"][name] = "must-not-pass"
                with self.assertRaises(ValueError):
                    build_render_service_payload(**args)

    def test_requires_discord_token(self):
        args = self.valid_args()
        args["extra_env"] = {}
        with self.assertRaises(ValueError):
            build_render_service_payload(**args)


    def test_render_payload_allows_explicit_zai_api_key(self):
        args = self.valid_args()
        args["extra_env"]["ZAI_API_KEY"] = "dedicated-zai-key"
        payload = build_render_service_payload(**args)
        zai_env = next(item for item in payload["envVars"] if item["key"] == "ZAI_API_KEY")
        self.assertEqual(zai_env["value"], "dedicated-zai-key")

    def test_requires_zai_key_when_python_reads_it(self):
        self.assertTrue(requires_zai_api_key({
            "main.py": 'import os\nkey = os.getenv("ZAI_API_KEY")'
        }))
        self.assertTrue(requires_zai_api_key({
            "main.py": 'import os\nkey = os.environ.get("ZAI_API_KEY")'
        }))
        self.assertTrue(requires_zai_api_key({
            "main.py": 'import os\nkey = os.environ["ZAI_API_KEY"]'
        }))

    def test_detects_keyword_form_zai_environment_reads(self):
        self.assertTrue(requires_zai_api_key({
            "main.py": 'import os\nkey = os.getenv(key="ZAI_API_KEY")'
        }))
        self.assertTrue(requires_zai_api_key({
            "main.py": 'import os\nkey = os.environ.get(key="ZAI_API_KEY")'
        }))

    def test_detects_zai_key_reads_through_aliases(self):
        self.assertTrue(requires_zai_api_key({
            "main.py": (
                "from os import getenv as read_env\n"
                "KEY_NAME = 'ZAI_API_KEY'\n"
                "key = read_env(KEY_NAME)\n"
            )
        }))

    def test_detects_zai_key_reads_through_environment_object_aliases(self):
        self.assertTrue(requires_zai_api_key({
            "main.py": (
                "import os\n"
                "env = os.environ\n"
                "key = env.get('ZAI_API_KEY')\n"
            )
        }))
        self.assertTrue(requires_zai_api_key({
            "main.py": (
                "import os\n"
                "first = os.environ\n"
                "second = first\n"
                "key = second['ZAI_API_KEY']\n"
            )
        }))

    def test_detects_zai_key_reads_through_os_module_alias(self):
        self.assertTrue(requires_zai_api_key({
            "main.py": (
                "import os\n"
                "runtime = os\n"
                "key = runtime.getenv('ZAI_API_KEY')\n"
            )
        }))

    def test_detects_zai_key_reads_through_getenv_function_alias(self):
        self.assertTrue(requires_zai_api_key({
            "main.py": (
                "import os\n"
                "read_env = os.getenv\n"
                "get_secret = read_env\n"
                "key = get_secret('ZAI_API_KEY')\n"
            )
        }))

    def test_detects_zai_key_reads_through_getattr_aliases(self):
        for source in (
            "import os\nget_env = getattr(os, 'getenv')\nkey = get_env('ZAI_API_KEY')\n",
            "import os\nlookup = getattr\nget_env = lookup(os, 'getenv')\nkey = get_env('ZAI_API_KEY')\n",
            "import os\nread = getattr(os.environ, 'get')\nkey = read('ZAI_API_KEY')\n",
            "import os\nfrom builtins import getattr as lookup\nread = lookup(os, 'getenv')\nkey = read('ZAI_API_KEY')\n",
        ):
            with self.subTest(source=source):
                self.assertTrue(requires_zai_api_key({"main.py": source}))

    def test_does_not_require_zai_key_for_readme_or_comment(self):
        self.assertFalse(requires_zai_api_key({
            "README.md": "Set ZAI_API_KEY if needed",
            "main.py": "# ZAI_API_KEY\nprint('hello')",
        }))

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



class ExistingRenderServiceTests(unittest.TestCase):
    def setUp(self):
        self.expected = {
            "service": {
                "id": "srv_expected123",
                "name": "grox-order-1001-ab12cd",
                "ownerId": "owner_123",
                "type": "web_service",
                "repo": "https://github.com/owner/grox-projects.git",
                "branch": "grox/order-1001",
                "rootDir": "generated_projects/order_1001_ab12cd",
            },
            "cursor": "opaque-cursor",
        }

    def find(self, data):
        from render_deploy import find_existing_render_service
        return find_existing_render_service(
            data,
            service_name="grox-order-1001-ab12cd",
            owner_id="owner_123",
            repo="owner/grox-projects",
            branch="grox/order-1001",
            root_dir="generated_projects/order_1001_ab12cd",
        )

    def test_finds_exact_wrapped_service(self):
        result = self.find([self.expected])
        self.assertEqual(result["id"], "srv_expected123")

    def test_accepts_github_ssh_repository_url(self):
        record = {"service": dict(self.expected["service"], repo="git@github.com:owner/grox-projects.git")}
        self.assertEqual(self.find([record])["id"], "srv_expected123")

    def test_returns_none_when_service_name_is_absent(self):
        record = {"service": dict(self.expected["service"], name="some-other-service")}
        self.assertIsNone(self.find([record]))

    def test_rejects_same_name_with_wrong_owner(self):
        record = {"service": dict(self.expected["service"], ownerId="another_owner")}
        with self.assertRaises(RuntimeError):
            self.find([record])

    def test_rejects_same_name_with_wrong_repository(self):
        record = {"service": dict(self.expected["service"], repo="https://github.com/other/project")}
        with self.assertRaises(RuntimeError):
            self.find([record])

    def test_rejects_same_name_with_wrong_branch(self):
        record = {"service": dict(self.expected["service"], branch="main")}
        with self.assertRaises(RuntimeError):
            self.find([record])

    def test_rejects_same_name_with_wrong_root_directory(self):
        record = {"service": dict(self.expected["service"], rootDir="generated_projects/other")}
        with self.assertRaises(RuntimeError):
            self.find([record])

    def test_rejects_duplicate_exact_names(self):
        with self.assertRaises(RuntimeError):
            self.find([self.expected, self.expected])

    def test_rejects_unexpected_list_shape(self):
        with self.assertRaises(RuntimeError):
            self.find({"services": "not-a-list"})


if __name__ == "__main__":
    unittest.main()


class ReadinessMessageTests(unittest.TestCase):
    def test_readiness_requires_identity_returned_by_discord_api(self):
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        main_source = (root / "main.py").read_text(encoding="utf-8")
        identity_source = (root / "discord_identity.py").read_text(encoding="utf-8")
        self.assertIn("_request_discord_identity", identity_source)
        self.assertIn("https://discord.com/api/v10/users/@me", identity_source)
        self.assertIn("discord_bot_identity_matches(expected_bot_id, bot_id)", main_source)
        self.assertIn("ID, отриманим напряму від Discord API", main_source)
        self.assertIn("expected_bot_id=expected_generated_bot_id", main_source)


