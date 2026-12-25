import unittest

from render_deploy import build_render_service_payload, normalize_render_service_response, normalize_discord_token, requires_groq_api_key, validate_bot2_storage


class RenderCreationOutcomeTests(unittest.TestCase):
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
        self.assertEqual(payload["autoDeploy"], "no")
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


    def test_rejects_dot_segment_in_root_path(self):
        args = self.valid_args()
        args["root_dir"] = "generated_projects/./order_1001_ab12cd"
        with self.assertRaises(ValueError):
            build_render_service_payload(**args)

    def test_rejects_empty_segment_in_root_path(self):
        args = self.valid_args()
        args["root_dir"] = "generated_projects//order_1001_ab12cd"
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

    def test_detects_groq_key_reads_through_os_environ_mapping_alias(self):
        self.assertTrue(requires_groq_api_key({
            "main.py": (
                "import os\n"
                "env = os.environ\n"
                "key = env.get('GROQ_API_KEY')\n"
            )
        }))
        self.assertTrue(requires_groq_api_key({
            "main.py": (
                "import os\n"
                "env = os.environ\n"
                "key = env['GROQ_API_KEY']\n"
            )
        }))

    def test_detects_groq_key_reads_through_imported_environ_alias(self):
        self.assertTrue(requires_groq_api_key({
            "main.py": (
                "from os import environ\n"
                "env = environ\n"
                "key = env.get('GROQ_API_KEY')\n"
            )
        }))

    def test_detects_groq_key_reads_through_dict_copied_environ_aliases(self):
        self.assertTrue(requires_groq_api_key({
            "main.py": (
                "import os\n"
                "env = dict(os.environ)\n"
                "key = env.get('GROQ_API_KEY')\n"
            )
        }))
        self.assertTrue(requires_groq_api_key({
            "main.py": (
                "from os import environ\n"
                "env = dict(environ)\n"
                "key = env['GROQ_API_KEY']\n"
            )
        }))

    def test_detects_groq_key_reads_through_dict_keyword_copies(self):
        self.assertTrue(requires_groq_api_key({
            "main.py": (
                "import os\n"
                "env = dict(os.environ, OTHER='value')\n"
                "key = env.get('GROQ_API_KEY')\n"
            )
        }))
        self.assertTrue(requires_groq_api_key({
            "main.py": (
                "import os\n"
                "env = dict(**os.environ)\n"
                "key = env['GROQ_API_KEY']\n"
            )
        }))

    def test_detects_groq_key_reads_through_nested_mapping_copies(self):
        self.assertTrue(requires_groq_api_key({
            "main.py": (
                "import os\n"
                "env = dict(os.environ.copy())\n"
                "key = env.get('GROQ_API_KEY')\n"
            )
        }))
        self.assertTrue(requires_groq_api_key({
            "main.py": (
                "import os\n"
                "env = os.environ.copy().copy()\n"
                "key = env['GROQ_API_KEY']\n"
            )
        }))

    def test_detects_groq_key_reads_through_environ_unpacking(self):
        self.assertTrue(requires_groq_api_key({
            "main.py": (
                "import os\n"
                "env = {**os.environ}\n"
                "key = env.get('GROQ_API_KEY')\n"
            )
        }))
        self.assertTrue(requires_groq_api_key({
            "main.py": (
                "from os import environ\n"
                "env = {**environ}\n"
                "key = env['GROQ_API_KEY']\n"
            )
        }))

    def test_detects_groq_key_reads_through_copied_environ_aliases(self):
        self.assertTrue(requires_groq_api_key({
            "main.py": (
                "import os\n"
                "env = os.environ.copy()\n"
                "key = env.get('GROQ_API_KEY')\n"
            )
        }))
        self.assertTrue(requires_groq_api_key({
            "main.py": (
                "import os\n"
                "env = os.environ\n"
                "copied = env.copy()\n"
                "key = copied['GROQ_API_KEY']\n"
            )
        }))

    def test_detects_groq_key_reads_through_mapping_pop_and_setdefault(self):
        for expression in (
            "os.environ.pop('GROQ_API_KEY')",
            "os.environ.setdefault('GROQ_API_KEY', '')",
            "os.environ.__getitem__('GROQ_API_KEY')",
            "env.pop('GROQ_API_KEY')",
            "env.setdefault('GROQ_API_KEY', '')",
        ):
            with self.subTest(expression=expression):
                source = "import os\nenv = os.environ\nvalue = " + expression + "\n"
                self.assertTrue(requires_groq_api_key({"main.py": source}))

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

    def test_detects_groq_key_reads_through_literal_concatenation(self):
        sources = (
            'import os\nkey = os.getenv("GROQ_" + "API_KEY")',
            'import os\nkey = os.environ["GROQ_" + "API_KEY"]',
            'import os\nKEY_NAME = "GROQ_" + "API_KEY"\nkey = os.getenv(KEY_NAME)',
            'from os import environ as env\nPREFIX = "GROQ_"\nKEY_NAME = PREFIX + "API_KEY"\nkey = env.get(KEY_NAME)',
        )
        for source in sources:
            with self.subTest(source=source):
                self.assertTrue(requires_groq_api_key({"main.py": source}))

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
            {"service": {"id": "srv_123", "name": "fallback-name", "serviceDetails": {"url": "https://fallback-name.onrender.com/"}}},
            "fallback-name",
        )
        self.assertEqual(result, {"id": "srv_123", "url": "https://fallback-name.onrender.com", "name": "fallback-name"})

    def test_rejects_mismatched_service_name(self):
        with self.assertRaises(RuntimeError):
            normalize_render_service_response(
                {"service": {"id": "srv_123", "name": "different-service"}},
                "expected-service",
            )

    def test_accepts_top_level_url(self):
        result = normalize_render_service_response(
            {"id": "srv_123", "url": "https://fallback-name.onrender.com"},
            "fallback-name",
        )
        self.assertEqual(result["url"], "https://fallback-name.onrender.com")

    def test_explicit_null_service_name_uses_expected_name(self):
        result = normalize_render_service_response(
            {
                "id": "srv_123",
                "name": None,
                "url": "https://fallback-name.onrender.com",
            },
            "fallback-name",
        )
        self.assertEqual(result["name"], "fallback-name")

    def test_rejects_missing_service_id(self):
        with self.assertRaises(RuntimeError):
            normalize_render_service_response({"url": "https://fallback-name.onrender.com"}, "name")

    def test_normalizes_whitespace_around_service_id(self):
        result = normalize_render_service_response(
            {
                "id": "  srv_123  ",
                "url": "https://fallback-name.onrender.com",
            },
            "fallback-name",
        )
        self.assertEqual(result["id"], "srv_123")

    def test_rejects_non_string_service_id(self):
        for service_id in (None, 123, [], {}):
            with self.subTest(service_id=service_id):
                with self.assertRaises(RuntimeError):
                    normalize_render_service_response(
                        {
                            "id": service_id,
                            "url": "https://fallback-name.onrender.com",
                        },
                        "fallback-name",
                    )

    def test_rejects_invalid_service_url(self):
        with self.assertRaises(RuntimeError):
            normalize_render_service_response(
                {"id": "srv_123", "url": "http://fallback-name.onrender.com"},
                "fallback-name",
            )

    def test_rejects_service_url_for_another_hostname(self):
        with self.assertRaises(RuntimeError):
            normalize_render_service_response(
                {"id": "srv_123", "url": "https://attacker.example"},
                "fallback-name",
            )


class RenderReconciliationIdentityTests(unittest.TestCase):
    def valid_service(self):
        return {
            "id": "srv_123",
            "name": "grox-order-1001-ab12cd",
            "ownerId": "owner_123",
            "type": "web_service",
            "repo": "https://github.com/owner/grox-projects.git",
            "branch": "generated-projects/order_1001_ab12cd",
            "rootDir": "generated_projects/order_1001_ab12cd",
        }

    def test_accepts_exact_service_identity(self):
        from render_deploy import render_service_matches_request
        self.assertTrue(render_service_matches_request(
            self.valid_service(),
            service_name="grox-order-1001-ab12cd",
            owner_id="owner_123",
            repo="owner/grox-projects",
            branch="generated-projects/order_1001_ab12cd",
            root_dir="generated_projects/order_1001_ab12cd",
        ))

    def test_rejects_each_mismatched_identity_field(self):
        from render_deploy import render_service_matches_request
        expected = {
            "service_name": "grox-order-1001-ab12cd",
            "owner_id": "owner_123",
            "repo": "owner/grox-projects",
            "branch": "generated-projects/order_1001_ab12cd",
            "root_dir": "generated_projects/order_1001_ab12cd",
        }
        mutations = {
            "name": "grox-order-1001-wrong1",
            "ownerId": "owner_other",
            "type": "static_site",
            "repo": "https://github.com/owner/other-repo.git",
            "branch": "main",
            "rootDir": "generated_projects/other",
            "id": None,
        }
        for field, value in mutations.items():
            with self.subTest(field=field):
                service = self.valid_service()
                service[field] = value
                self.assertFalse(render_service_matches_request(service, **expected))

    def test_accepts_repo_url_without_git_suffix(self):
        from render_deploy import render_service_matches_request
        service = self.valid_service()
        service["repo"] = "https://github.com/owner/grox-projects"
        self.assertTrue(render_service_matches_request(
            service,
            service_name="grox-order-1001-ab12cd",
            owner_id="owner_123",
            repo="owner/grox-projects",
            branch="generated-projects/order_1001_ab12cd",
            root_dir="generated_projects/order_1001_ab12cd",
        ))


class RenderServiceCandidateSelectionTests(unittest.TestCase):
    def test_selects_single_exact_name_from_wrapped_or_plain_entries(self):
        from render_deploy import select_render_service_candidate
        candidate = {"id": "srv_123", "name": "grox-order-1001"}
        self.assertEqual(select_render_service_candidate([
            {"service": candidate},
            {"id": "srv_other", "name": "different-name"},
        ], "grox-order-1001"), candidate)
        self.assertEqual(select_render_service_candidate([
            candidate
        ], "grox-order-1001"), candidate)

    def test_returns_none_when_no_exact_name_exists(self):
        from render_deploy import select_render_service_candidate
        self.assertIsNone(select_render_service_candidate([
            {"id": "srv_123", "name": "grox-order-1001-extra"}
        ], "grox-order-1001"))

    def test_rejects_ambiguous_duplicate_names(self):
        from render_deploy import select_render_service_candidate
        with self.assertRaises(RuntimeError):
            select_render_service_candidate([
                {"id": "srv_123", "name": "grox-order-1001"},
                {"service": {"id": "srv_456", "name": "grox-order-1001"}},
            ], "grox-order-1001")

    def test_rejects_unexpected_list_response(self):
        from render_deploy import select_render_service_candidate
        with self.assertRaises(RuntimeError):
            select_render_service_candidate({"items": []}, "grox-order-1001")


class RenderRecoveryPayloadTests(unittest.TestCase):
    def test_persists_service_id_when_render_url_is_not_available_yet(self):
        from render_deploy import render_recovery_payload_updates
        service_name = "grox-order-1001-ab12cd"
        self.assertEqual(render_recovery_payload_updates(
            "srv_123", None, service_name=service_name
        ), {
            "render_service_id": "srv_123",
            "status": "DEPLOYMENT_RECOVERED",
        })
        self.assertEqual(render_recovery_payload_updates(
            "srv_123", "  ", service_name=service_name
        ), {
            "render_service_id": "srv_123",
            "status": "DEPLOYMENT_RECOVERED",
        })

    def test_persists_and_normalizes_available_service_url(self):
        from render_deploy import render_recovery_payload_updates
        service_name = "grox-order-1001-ab12cd"
        self.assertEqual(render_recovery_payload_updates(
            " srv_123 ",
            " https://grox-order-1001-ab12cd.onrender.com/ ",
            service_name=service_name,
        ), {
            "render_service_id": "srv_123",
            "status": "DEPLOYMENT_RECOVERED",
            "deployment_url": "https://grox-order-1001-ab12cd.onrender.com",
        })

    def test_rejects_url_for_a_different_host(self):
        from render_deploy import render_recovery_payload_updates
        with self.assertRaises(ValueError):
            render_recovery_payload_updates(
                "srv_123",
                "https://attacker.example",
                service_name="grox-order-1001-ab12cd",
            )

    def test_rejects_missing_service_id(self):
        from render_deploy import render_recovery_payload_updates
        for service_id in (None, "", "  "):
            with self.subTest(service_id=service_id):
                with self.assertRaises(ValueError):
                    render_recovery_payload_updates(
                        service_id, None, service_name="grox-order-1001-ab12cd"
                    )


class RenderOwnerSelectionTests(unittest.TestCase):
    def test_selects_first_workspace_from_render_list(self):
        from render_deploy import render_owner_id_from_response
        self.assertEqual(render_owner_id_from_response([
            {"id": "owner_primary"},
            {"id": "owner_secondary"},
        ]), "owner_primary")

    def test_supports_wrapped_response_and_nested_owner(self):
        from render_deploy import render_owner_id_from_response
        self.assertEqual(render_owner_id_from_response({
            "owners": [{"owner": {"id": "owner_nested"}, "id": "owner_wrapper"}]
        }), "owner_nested")
        self.assertEqual(render_owner_id_from_response({
            "items": [{"id": "owner_items"}]
        }), "owner_items")

    def test_rejects_missing_or_malformed_workspace(self):
        from render_deploy import render_owner_id_from_response
        for data in (None, {}, {"owners": []}, [{"id": " "}], [{"owner": {}}]):
            with self.subTest(data=data):
                self.assertIsNone(render_owner_id_from_response(data))


class RenderRecoveryOperationTests(unittest.TestCase):
    def valid_operation(self):
        return {
            "provider": "render",
            "operation_kind": "create_service",
            "state": "CONFIRMED",
            "provider_identity": {
                "service_name": "grox-order-1001-ab12cd",
                "repository": "owner/grox-projects",
                "branch": "generated-projects/order_1001_ab12cd",
                "root_dir": "generated_projects/order_1001_ab12cd",
                "project_commit_sha": "a" * 40,
                "service_type": "web_service",
                "runtime": "python",
                "plan": "free",
                "region": "frankfurt",
                "health_check_path": "/",
            },
            "fingerprint_version": "sha256-json-v1",
            "request_fingerprint": "sha256:" + "b" * 64,
            "result": {"id": "srv_123", "url": "https://fallback-name.onrender.com"},
        }

    def test_accepts_confirmed_render_operation_with_service_evidence(self):
        from render_deploy import render_recovery_operation_matches
        operation = self.valid_operation()
        self.assertTrue(render_recovery_operation_matches(
            operation, expected_identity=operation["provider_identity"]
        ))
        operation["result"] = {"url": "https://fallback-name.onrender.com"}
        self.assertFalse(render_recovery_operation_matches(
            operation, expected_identity=operation["provider_identity"]
        ))

    def test_startup_recovery_rejects_unresolved_render_operations(self):
        from render_deploy import render_recovery_operation_matches
        for state in ("PLANNED", "SUBMISSION_POSSIBLE", "OUTCOME_UNKNOWN", "REJECTED_NO_EFFECT"):
            with self.subTest(state=state):
                operation = self.valid_operation()
                operation["state"] = state
                self.assertFalse(render_recovery_operation_matches(
                    operation, expected_identity=operation["provider_identity"]
                ))

    def test_rejects_missing_or_mismatched_operation_evidence(self):
        from render_deploy import render_recovery_operation_matches
        expected = self.valid_operation()["provider_identity"]
        mutations = {
            "provider": "github",
            "operation_kind": "publish_repository",
            "state": "PLANNED",
            "provider_identity": {"service_name": "other"},
            "fingerprint_version": "sha256-json-v0",
            "request_fingerprint": "not-a-fingerprint",
        }
        for field, value in mutations.items():
            with self.subTest(field=field):
                operation = self.valid_operation()
                operation[field] = value
                self.assertFalse(render_recovery_operation_matches(
                    operation, expected_identity=expected
                ))
        self.assertFalse(render_recovery_operation_matches(
            None, expected_identity=expected
        ))


class RenderRecoveryIdentityTests(unittest.TestCase):
    def test_extracts_complete_persisted_identity(self):
        from render_deploy import render_recovery_identity_from_order
        payload = {
            "render_service_name": "grox-order-1001-ab12cd",
            "project_repo_path": "generated_projects/order_1001_ab12cd",
            "project_branch": "generated-projects/order_1001_ab12cd",
        }
        self.assertEqual(render_recovery_identity_from_order(payload), {
            "service_name": "grox-order-1001-ab12cd",
            "root_dir": "generated_projects/order_1001_ab12cd",
            "branch": "generated-projects/order_1001_ab12cd",
        })

    def test_ignores_legacy_or_incomplete_order_payloads(self):
        from render_deploy import render_recovery_identity_from_order
        self.assertIsNone(render_recovery_identity_from_order({}))
        self.assertIsNone(render_recovery_identity_from_order(None))
        self.assertIsNone(render_recovery_identity_from_order({
            "render_service_name": "grox-order-1001-ab12cd",
            "project_repo_path": "generated_projects/order_1001_ab12cd",
        }))
        self.assertIsNone(render_recovery_identity_from_order({
            "render_service_name": " ",
            "project_repo_path": "generated_projects/order_1001_ab12cd",
            "project_branch": "generated-projects/order_1001_ab12cd",
        }))

    def test_image_recovery_requires_all_three_persisted_image_fields(self):
        from render_deploy import render_recovery_identity_from_order

        base = {
            "render_service_name": "grox-order-1001-ab12cd",
            "project_repo_path": "generated_projects/order_1001_ab12cd",
            "project_branch": "generated-projects/order_1001_ab12cd",
        }
        image = {
            "container_image_ref": (
                "ghcr.io/artemworkdesign20260-hue/grox-generated-projects@sha256:"
                + "a" * 64
            ),
            "container_image_digest": "sha256:" + "a" * 64,
            "render_registry_credential_id": "rcred_123",
        }
        recovered = render_recovery_identity_from_order({**base, **image})
        self.assertEqual(recovered["image_ref"], image["container_image_ref"])
        self.assertEqual(recovered["image_digest"], image["container_image_digest"])
        self.assertEqual(recovered["registry_credential_id"], "rcred_123")

        for omitted in image:
            partial = dict(image)
            partial.pop(omitted)
            with self.subTest(omitted=omitted):
                self.assertIsNone(render_recovery_identity_from_order({
                    **base, **partial
                }))

    def test_image_recovery_rejects_mismatched_digest_and_credential(self):
        from render_deploy import render_recovery_identity_from_order

        base = {
            "render_service_name": "grox-order-1001-ab12cd",
            "project_repo_path": "generated_projects/order_1001_ab12cd",
            "project_branch": "generated-projects/order_1001_ab12cd",
            "container_image_ref": (
                "ghcr.io/artemworkdesign20260-hue/grox-generated-projects@sha256:"
                + "a" * 64
            ),
            "container_image_digest": "sha256:" + "a" * 64,
            "render_registry_credential_id": "rcred_123",
        }
        mutations = {
            "container_image_digest": "sha256:" + "b" * 64,
            "render_registry_credential_id": "../credential",
        }
        for field, value in mutations.items():
            with self.subTest(field=field):
                self.assertIsNone(render_recovery_identity_from_order({
                    **base, field: value
                }))


if __name__ == "__main__":
    unittest.main()
