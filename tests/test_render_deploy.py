import unittest

from render_deploy import build_render_service_payload, normalize_render_service_response, normalize_discord_token, requires_groq_api_key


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

    def test_invalid_status_values_are_ambiguous(self):
        from render_deploy import render_creation_outcome_uncertain
        for status in (None, True, False, "500", 99, 600, -1):
            with self.subTest(status=status):
                self.assertTrue(render_creation_outcome_uncertain(status))

    def test_creation_error_preserves_certainty_flag(self):
        from render_deploy import RenderServiceCreationError
        definitive = RenderServiceCreationError("rejected", creation_uncertain=False)
        ambiguous = RenderServiceCreationError("timeout", creation_uncertain=True)
        self.assertFalse(definitive.creation_uncertain)
        self.assertTrue(ambiguous.creation_uncertain)


class RenderServicePaginationTests(unittest.TestCase):
    def test_extracts_last_cursor_from_valid_page(self):
        from render_deploy import render_service_page_cursor
        page = [
            {"cursor": "cursor-a", "service": {"id": "srv-a"}},
            {"cursor": "cursor-b", "service": {"id": "srv-b"}},
        ]
        self.assertEqual(render_service_page_cursor(page), "cursor-b")

    def test_empty_page_marks_pagination_exhausted(self):
        from render_deploy import render_service_page_cursor
        self.assertIsNone(render_service_page_cursor([]))

    def test_rejects_malformed_entries_and_missing_cursors(self):
        from render_deploy import render_service_page_cursor
        for page in ([None], [{"service": {"id": "srv-a"}}]):
            with self.subTest(page=page):
                with self.assertRaises(RuntimeError):
                    render_service_page_cursor(page)

    def test_rejects_repeated_cursor(self):
        from render_deploy import render_service_page_cursor
        with self.assertRaisesRegex(RuntimeError, "repeated"):
            render_service_page_cursor(
                [{"cursor": "cursor-a"}],
                seen_cursors={"cursor-a"},
            )

    def test_rejects_duplicate_cursors_within_one_page(self):
        from render_deploy import render_service_page_cursor
        with self.assertRaisesRegex(RuntimeError, "repeated"):
            render_service_page_cursor([
                {"cursor": "cursor-a"},
                {"cursor": "cursor-a"},
            ])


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

    def test_bot2_payload_fails_closed_even_with_a_valid_database_url(self):
        args = self.valid_args()
        args["is_bot2_service"] = True
        args["extra_env"].update({
            "BOT2_MODE": "1",
            "BOT2_MIN_GUILD_MEMBERS": "500",
            "DATABASE_URL": "postgresql://tenant:secret@example/db",
        })
        with self.assertRaisesRegex(ValueError, "ізоляції бази даних"):
            build_render_service_payload(**args)

    def test_bot2_payload_fails_closed_without_a_database_url_too(self):
        args = self.valid_args()
        args["is_bot2_service"] = True
        with self.assertRaisesRegex(ValueError, "ізоляції бази даних"):
            build_render_service_payload(**args)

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

    def test_rejects_control_plane_and_unrelated_platform_secrets(self):
        forbidden_keys = (
            "GITHUB_TOKEN",
            "RENDER_API_KEY",
            "GROX_DATABASE_URL",
            "GROX_BUILDER_GROQ_API_KEY",
            "GROQ_API_KEY",
            "NEON_API_KEY",
            "NEON_API_TOKEN",
            "NEON_ORG_ID",
            "NEON_PROJECT_ID",
            "NEON_TENANT_KEY_SECRET",
            "NEON_REGION_ID",
            "DATABASE_URL",
            "BOT2_DATABASE_URL",
            "TELEGRAM_BOT_TOKEN",
            "TELEGRAM_API_ID",
            "TELEGRAM_API_HASH",
            "VERCEL_TOKEN",
        )
        for key in forbidden_keys:
            with self.subTest(key=key):
                args = self.valid_args()
                args["extra_env"][key] = "must-not-reach-generated-service"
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
            {"service": {"id": "srv_123", "name": "fallback-name", "serviceDetails": {"url": "https://example.onrender.com/"}}},
            "fallback-name",
        )
        self.assertEqual(result, {"id": "srv_123", "url": "https://example.onrender.com", "name": "fallback-name"})

    def test_rejects_mismatched_service_name(self):
        with self.assertRaises(RuntimeError):
            normalize_render_service_response(
                {"service": {"id": "srv_123", "name": "different-service"}},
                "expected-service",
            )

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

    def test_rejects_missing_expected_identity_fields(self):
        from render_deploy import render_service_matches_request
        expected = {
            "service_name": "grox-order-1001-ab12cd",
            "owner_id": "owner_123",
            "repo": "owner/grox-projects",
            "branch": "generated-projects/order_1001_ab12cd",
            "root_dir": "generated_projects/order_1001_ab12cd",
        }
        for field in expected:
            with self.subTest(field=field):
                incomplete = dict(expected, **{field: ""})
                self.assertFalse(render_service_matches_request(
                    self.valid_service(), **incomplete
                ))
        self.assertFalse(render_service_matches_request(
            self.valid_service(),
            service_name="grox-order-1001-ab12cd",
            owner_id="owner_123",
            repo="owner-only",
            branch="generated-projects/order_1001_ab12cd",
            root_dir="generated_projects/order_1001_ab12cd",
        ))

    def test_rejects_malformed_expected_repository_paths(self):
        from render_deploy import render_service_matches_request
        expected = {
            "service_name": "grox-order-1001-ab12cd",
            "owner_id": "owner_123",
            "branch": "generated-projects/order_1001_ab12cd",
            "root_dir": "generated_projects/order_1001_ab12cd",
        }
        for repo in (
            "owner-only",
            "owner/repo/extra",
            "owner/../repo",
            "owner/repo?admin=true",
            "owner/repo#fragment",
            "owner/re po",
            "https://github.com/owner/repo",
            "owner/%2e%2e",
        ):
            with self.subTest(repo=repo):
                self.assertFalse(render_service_matches_request(
                    self.valid_service(), repo=repo, **expected
                ))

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
        self.assertEqual(render_recovery_payload_updates("srv_123", None), {
            "render_service_id": "srv_123",
            "status": "DEPLOYMENT_RECOVERED",
        })
        self.assertEqual(render_recovery_payload_updates("srv_123", "  "), {
            "render_service_id": "srv_123",
            "status": "DEPLOYMENT_RECOVERED",
        })

    def test_persists_and_normalizes_available_service_url(self):
        from render_deploy import render_recovery_payload_updates
        self.assertEqual(render_recovery_payload_updates(
            " srv_123 ", " https://example.onrender.com/ "
        ), {
            "render_service_id": "srv_123",
            "status": "DEPLOYMENT_RECOVERED",
            "deployment_url": "https://example.onrender.com",
        })

    def test_rejects_missing_service_id(self):
        from render_deploy import render_recovery_payload_updates
        for service_id in (None, "", "  "):
            with self.subTest(service_id=service_id):
                with self.assertRaises(ValueError):
                    render_recovery_payload_updates(service_id, None)


class RenderOwnerSelectionTests(unittest.TestCase):
    def test_rejects_ambiguous_multiple_workspaces(self):
        from render_deploy import render_owner_id_from_response
        self.assertIsNone(render_owner_id_from_response([
            {"id": "owner_primary"},
            {"id": "owner_secondary"},
        ]))

    def test_accepts_repeated_records_for_the_same_workspace(self):
        from render_deploy import render_owner_id_from_response
        self.assertEqual(render_owner_id_from_response([
            {"id": "owner_primary"},
            {"owner": {"id": "owner_primary"}},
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


class RenderRecoveryIdentityTests(unittest.TestCase):
    def test_extracts_complete_persisted_identity(self):
        from render_deploy import render_recovery_identity_from_order
        payload = {
            "render_workspace_id": "workspace-qa-123",
            "render_service_id": "srv-abc123",
            "render_service_name": "grox-order-1001-ab12cd",
            "render_owner_id": "workspace-qa-123",
            "render_repo": "owner/repository",
            "project_repo_path": "generated_projects/order_1001_ab12cd",
            "project_branch": "generated-projects/order_1001_ab12cd",
        }
        self.assertEqual(render_recovery_identity_from_order(payload), {
            "workspace_id": "workspace-qa-123",
            "service_id": "srv-abc123",
            "service_name": "grox-order-1001-ab12cd",
            "owner_id": "workspace-qa-123",
            "repo": "owner/repository",
            "root_dir": "generated_projects/order_1001_ab12cd",
            "branch": "generated-projects/order_1001_ab12cd",
        })

    def test_accepts_complete_precreate_identity_without_service_id(self):
        from render_deploy import render_recovery_identity_from_order
        payload = {
            "render_workspace_id": "workspace-qa-123",
            "render_service_name": "grox-order-1001-ab12cd",
            "render_owner_id": "workspace-qa-123",
            "render_repo": "owner/repository",
            "project_repo_path": "generated_projects/order_1001_ab12cd",
            "project_branch": "generated-projects/order_1001_ab12cd",
        }
        identity = render_recovery_identity_from_order(payload)
        self.assertIsNotNone(identity)
        self.assertIsNone(identity["service_id"])
        self.assertEqual(identity["workspace_id"], "workspace-qa-123")

    def test_rejects_invalid_persisted_service_id_during_recovery(self):
        from render_deploy import render_recovery_identity_from_order
        payload = {
            "render_workspace_id": "workspace-qa-123",
            "render_service_id": "bad/id",
            "render_service_name": "grox-order-1001-ab12cd",
            "render_owner_id": "workspace-qa-123",
            "render_repo": "owner/repository",
            "project_repo_path": "generated_projects/order_1001_ab12cd",
            "project_branch": "generated-projects/order_1001_ab12cd",
        }
        self.assertIsNone(render_recovery_identity_from_order(payload))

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


if __name__ == "__main__":
    unittest.main()


class RenderResourceObservationTests(unittest.TestCase):
    def setUp(self):
        self.identity = {
            "id": "srv-qa-123",
            "name": "grox-qa-resource",
            "ownerId": "owner-qa-123",
            "type": "web_service",
            "repo": "https://github.com/example/grox-projects.git",
            "branch": "qa/isolated-run",
            "rootDir": "generated_projects/qa-run",
        }
        self.expected = {
            "service_id": "srv-qa-123",
            "service_name": "grox-qa-resource",
            "owner_id": "owner-qa-123",
            "repo": "example/grox-projects",
            "branch": "qa/isolated-run",
            "root_dir": "generated_projects/qa-run",
            "previously_verified_identity": {
                "workspace_id": "workspace-qa-123",
                "service_id": "srv-qa-123",
                "service_name": "grox-qa-resource",
                "owner_id": "owner-qa-123",
                "repo": "example/grox-projects",
                "branch": "qa/isolated-run",
                "root_dir": "generated_projects/qa-run",
            },
            "credential_workspace_id": "workspace-qa-123",
            "authenticated": True,
        }

    def observe(self, status, service=None, **overrides):
        from render_deploy import render_service_observation
        args = dict(self.expected)
        args.update(overrides)
        return render_service_observation(status, service, **args)

    def test_exact_authenticated_read_confirms_present(self):
        self.assertEqual(self.observe(200, self.identity), "PRESENT")

    def test_404_confirms_absence_only_after_prior_identity_and_scope_verification(self):
        self.assertEqual(self.observe(404), "ABSENT")
        self.assertEqual(self.observe(404, previously_verified_identity=None), "UNKNOWN")
        self.assertEqual(self.observe(404, credential_workspace_id="workspace-other"), "UNKNOWN")
        self.assertEqual(self.observe(404, credential_workspace_id=""), "UNKNOWN")

    def test_404_requires_explicit_authenticated_read(self):
        self.assertEqual(self.observe(404, authenticated=False), "UNKNOWN")
        self.assertEqual(self.observe(404, authenticated=None), "UNKNOWN")
        self.assertEqual(self.observe(404, authenticated=1), "UNKNOWN")
        self.assertEqual(self.observe(404, authenticated=True), "ABSENT")

    def test_persisted_identity_mismatch_or_legacy_boolean_fails_closed(self):
        for field, value in (
            ("workspace_id", "workspace-other"),
            ("service_id", "srv-other"),
            ("service_name", "other-service"),
            ("owner_id", "owner-other"),
            ("repo", "other/repo"),
            ("branch", "main"),
            ("root_dir", "other"),
        ):
            with self.subTest(field=field):
                identity = dict(self.expected["previously_verified_identity"])
                identity[field] = value
                self.assertEqual(
                    self.observe(404, previously_verified_identity=identity),
                    "UNKNOWN",
                )
        self.assertEqual(
            self.observe(404, previously_verified_identity=True),
            "UNKNOWN",
        )
        identity = dict(self.expected["previously_verified_identity"], unexpected="value")
        self.assertEqual(
            self.observe(404, previously_verified_identity=identity),
            "UNKNOWN",
        )

    def test_404_requires_complete_previously_verified_identity(self):
        from render_deploy import render_service_observation
        expected = {
            "service_id": "srv_123",
            "service_name": "grox-order-1001-ab12cd",
            "owner_id": "owner_123",
            "repo": "owner/grox-projects",
            "branch": "generated-projects/order_1001_ab12cd",
            "root_dir": "generated_projects/order_1001_ab12cd",
            "previously_verified_identity": {
                "workspace_id": "workspace-qa-123",
                "service_id": "srv_123",
                "service_name": "grox-order-1001-ab12cd",
                "owner_id": "owner_123",
                "repo": "owner/grox-projects",
                "branch": "generated-projects/order_1001_ab12cd",
                "root_dir": "generated_projects/order_1001_ab12cd",
            },
            "credential_workspace_id": "workspace-qa-123",
            "authenticated": True,
        }
        identity_fields = {
            "service_name": "service_name",
            "owner_id": "owner_id",
            "repo": "repo",
            "branch": "branch",
            "root_dir": "root_dir",
        }
        for field, identity_field in identity_fields.items():
            with self.subTest(field=field):
                persisted = dict(expected["previously_verified_identity"])
                persisted[identity_field] = ""
                incomplete = dict(
                    expected,
                    **{
                        field: "",
                        "previously_verified_identity": persisted,
                    },
                )
                self.assertEqual(
                    render_service_observation(404, None, **incomplete),
                    "UNKNOWN",
                )
        incomplete_persisted_repo = dict(expected["previously_verified_identity"], repo="owner-only")
        incomplete_repo = dict(
            expected,
            repo="owner-only",
            previously_verified_identity=incomplete_persisted_repo,
        )
        self.assertEqual(
            render_service_observation(404, None, **incomplete_repo),
            "UNKNOWN",
        )

    def test_access_rate_limit_gone_and_server_errors_are_unknown(self):
        for status in (401, 403, 410, 429, 500, 502, 503):
            with self.subTest(status=status):
                self.assertEqual(self.observe(status), "UNKNOWN")

    def test_mismatched_or_malformed_success_response_is_unknown(self):
        for field, value in (
            ("id", "srv-other"),
            ("ownerId", "owner-other"),
            ("name", "other-service"),
            ("repo", "https://github.com/attacker/other.git"),
            ("branch", "main"),
            ("rootDir", "other"),
            ("type", "private_service"),
        ):
            with self.subTest(field=field):
                self.assertEqual(
                    self.observe(200, dict(self.identity, **{field: value})),
                    "UNKNOWN",
                )
        self.assertEqual(self.observe(200, None), "UNKNOWN")
        self.assertEqual(self.observe(200, []), "UNKNOWN")

    def test_invalid_service_identifier_cannot_prove_presence_or_absence(self):
        for service_id in ("srv 123", "?", "a", " srv-123 "):
            with self.subTest(service_id=service_id):
                self.assertEqual(self.observe(404, service_id=service_id), "UNKNOWN")
                self.assertEqual(
                    self.observe(200, self.identity, service_id=service_id),
                    "UNKNOWN",
                )

    def test_invalid_status_or_missing_service_id_is_unknown(self):
        self.assertEqual(self.observe(True, self.identity), "UNKNOWN")
        self.assertEqual(self.observe(404, service_id=""), "UNKNOWN")


class RenderDeleteAcknowledgementTests(unittest.TestCase):
    def test_only_documented_no_content_response_is_acknowledged(self):
        from render_deploy import render_delete_acknowledgement
        self.assertEqual(
            render_delete_acknowledgement(204, "srv-qa-123"),
            "DELETE_ACKNOWLEDGED",
        )
        for status in (200, 202, 400, 401, 403, 404, 409, 429, 500, 503):
            with self.subTest(status=status):
                self.assertEqual(
                    render_delete_acknowledgement(status, "srv-qa-123"),
                    "UNKNOWN",
                )

    def test_delete_acknowledgement_never_means_absent(self):
        from render_deploy import render_delete_acknowledgement
        result = render_delete_acknowledgement(204, "srv-qa-123")
        self.assertNotEqual(result, "ABSENT")
        self.assertNotEqual(result, "PRESENT")

    def test_invalid_service_id_or_boolean_status_is_unknown(self):
        from render_deploy import render_delete_acknowledgement
        self.assertEqual(render_delete_acknowledgement(204, ""), "UNKNOWN")
        self.assertEqual(render_delete_acknowledgement(True, "srv-qa-123"), "UNKNOWN")



class _FakeRenderResponse:
    def __init__(self, status, payload=None):
        self.status = status
        self.payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self, content_type=None):
        return self.payload


class _FakeRenderSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, *, headers):
        self.calls.append((url, dict(headers)))
        if not self.responses:
            raise AssertionError("unexpected Render API request")
        return self.responses.pop(0)


class RenderObserveApiAdapterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.expected = {
            "service_id": "srv-qa-123",
            "service_name": "grox-qa-resource",
            "owner_id": "owner-qa-123",
            "repo": "example/grox-projects",
            "branch": "qa/isolated-run",
            "root_dir": "generated_projects/qa-run",
            "previously_verified_identity": {
                "workspace_id": "workspace-qa-123",
                "service_id": "srv-qa-123",
                "service_name": "grox-qa-resource",
                "owner_id": "owner-qa-123",
                "repo": "example/grox-projects",
                "branch": "qa/isolated-run",
                "root_dir": "generated_projects/qa-run",
            },
            "credential_workspace_id": "workspace-qa-123",
        }

    async def observe(self, session, **overrides):
        from render_deploy import observe_render_service_via_api
        args = dict(self.expected)
        args.update(overrides)
        return await observe_render_service_via_api(
            session, "test-render-key", **args
        )

    async def test_exact_single_workspace_scope_then_authenticated_404(self):
        session = _FakeRenderSession([
            _FakeRenderResponse(200, [{"id": "workspace-qa-123"}]),
            _FakeRenderResponse(404),
        ])
        self.assertEqual(await self.observe(session), "ABSENT")
        self.assertEqual(
            [call[0] for call in session.calls],
            [
                "https://api.render.com/v1/owners",
                "https://api.render.com/v1/services/srv-qa-123",
            ],
        )
        self.assertTrue(all(
            call[1]["Authorization"] == "Bearer test-render-key"
            and call[1]["Accept"] == "application/json"
            for call in session.calls
        ))
        self.assertEqual(session.responses, [])

    async def test_multi_workspace_key_never_reads_service(self):
        session = _FakeRenderSession([
            _FakeRenderResponse(200, [
                {"id": "workspace-qa-123"},
                {"id": "workspace-shared-456"},
            ]),
        ])
        self.assertEqual(await self.observe(session), "UNKNOWN")
        self.assertEqual(
            [call[0] for call in session.calls],
            ["https://api.render.com/v1/owners"],
        )
        self.assertEqual(len(session.responses), 0)

    async def test_malformed_owner_listing_never_reads_service(self):
        for payload in (
            None,
            [],
            [{"id": "workspace-qa-123"}, None],
            [{"id": " "}],
            {"owners": "not-a-list"},
        ):
            with self.subTest(payload=payload):
                session = _FakeRenderSession([_FakeRenderResponse(200, payload)])
                self.assertEqual(await self.observe(session), "UNKNOWN")
                self.assertEqual(len(session.calls), 1)
                self.assertTrue(session.calls[0][0].endswith("/owners"))

    async def test_workspace_mismatch_and_owner_api_errors_fail_closed(self):
        for status, payload in (
            (403, None),
            (429, None),
            (500, None),
            (200, [{"id": "workspace-other"}]),
        ):
            with self.subTest(status=status, payload=payload):
                session = _FakeRenderSession([_FakeRenderResponse(status, payload)])
                self.assertEqual(await self.observe(session), "UNKNOWN")
                self.assertEqual(len(session.calls), 1)

    async def test_service_read_errors_are_never_absence(self):
        for status in (401, 403, 410, 429, 500, 503):
            with self.subTest(status=status):
                session = _FakeRenderSession([
                    _FakeRenderResponse(200, [{"id": "workspace-qa-123"}]),
                    _FakeRenderResponse(status),
                ])
                self.assertEqual(await self.observe(session), "UNKNOWN")
                self.assertEqual(len(session.calls), 2)

    async def test_invalid_key_or_service_identity_makes_no_request(self):
        for key, service_id in (("", "srv-qa-123"), (" key", "srv-qa-123"), ("key", "bad id")):
            with self.subTest(key=key, service_id=service_id):
                session = _FakeRenderSession([])
                from render_deploy import observe_render_service_via_api
                args = dict(self.expected, service_id=service_id)
                self.assertEqual(
                    await observe_render_service_via_api(session, key, **args),
                    "UNKNOWN",
                )
                self.assertEqual(session.calls, [])
