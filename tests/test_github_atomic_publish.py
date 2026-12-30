import unittest

from github_atomic_publish import build_github_tree_entries, generated_project_branch, validate_git_branch_name


class GitHubAtomicPublishTests(unittest.TestCase):
    def test_builds_all_files_under_project_root(self):
        entries = build_github_tree_entries(
            "generated_projects/order_1001_ab12cd",
            {"main.py": "print('ok')", "requirements.txt": "discord.py\n"},
        )
        self.assertEqual(len(entries), 2)
        self.assertEqual(
            [entry["path"] for entry in entries],
            [
                "generated_projects/order_1001_ab12cd/main.py",
                "generated_projects/order_1001_ab12cd/requirements.txt",
            ],
        )
        self.assertTrue(all(entry["type"] == "blob" for entry in entries))

    def test_rejects_empty_file_set(self):
        with self.assertRaises(ValueError):
            build_github_tree_entries("generated_projects/order_1_x", {})

    def test_rejects_parent_directory_traversal(self):
        with self.assertRaises(ValueError):
            build_github_tree_entries("generated_projects/order_1_x", {"../main.py": "bad"})

    def test_rejects_absolute_file_path(self):
        with self.assertRaises(ValueError):
            build_github_tree_entries("generated_projects/order_1_x", {"/tmp/main.py": "bad"})

    def test_rejects_windows_path_separator(self):
        with self.assertRaises(ValueError):
            build_github_tree_entries("generated_projects/order_1_x", {"sub\\main.py": "bad"})

    def test_rejects_non_text_content(self):
        with self.assertRaises(ValueError):
            build_github_tree_entries("generated_projects/order_1_x", {"main.py": b"bytes"})

    def test_rejects_invalid_project_root(self):
        with self.assertRaises(ValueError):
            build_github_tree_entries("../outside", {"main.py": "bad"})

    def test_rejects_dot_only_project_root(self):
        with self.assertRaises(ValueError):
            build_github_tree_entries(".", {"main.py": "bad"})

    def test_rejects_windows_separator_in_project_root(self):
        with self.assertRaises(ValueError):
            build_github_tree_entries("generated_projects\\\\order_1_x", {"main.py": "bad"})



    def test_rejects_file_directory_path_conflict(self):
        with self.assertRaisesRegex(ValueError, "Конфлікт файлу й каталогу"):
            build_github_tree_entries(
                "generated/order_1_x",
                {"config.py": "file", "config.py/settings.json": "{}"},
            )

    def test_rejects_reverse_file_directory_path_conflict(self):
        with self.assertRaisesRegex(ValueError, "Конфлікт файлу й каталогу"):
            build_github_tree_entries(
                "generated/order_1_x",
                {"config.py/settings.json": "{}", "config.py": "file"},
            )

    def test_rejects_dot_segment_in_filename(self):
        with self.assertRaises(ValueError):
            build_github_tree_entries(
                "generated/order_1_x", {"sub/./main.py": "bad"}
            )

    def test_rejects_empty_segment_in_filename(self):
        with self.assertRaises(ValueError):
            build_github_tree_entries(
                "generated/order_1_x", {"sub//main.py": "bad"}
            )

    def test_rejects_dot_segment_in_project_root(self):
        with self.assertRaises(ValueError):
            build_github_tree_entries(
                "generated/./order_1_x", {"main.py": "bad"}
            )

    def test_builds_isolated_branch_from_project_directory(self):
        self.assertEqual(
            generated_project_branch("generated_projects/order_1040_ab12cd"),
            "generated-projects/order_1040_ab12cd",
        )

    def test_supports_configured_branch_prefix(self):
        self.assertEqual(
            generated_project_branch("generated_projects/order_1040_ab12cd", "bots"),
            "bots/order_1040_ab12cd",
        )


    def test_generated_branch_rejects_dot_segment_in_project_root(self):
        with self.assertRaises(ValueError):
            generated_project_branch("generated_projects/./order_1_x")

    def test_generated_branch_rejects_empty_segment_in_project_root(self):
        with self.assertRaises(ValueError):
            generated_project_branch("generated_projects//order_1_x")

    def test_rejects_unsafe_branch_prefix(self):
        with self.assertRaises(ValueError):
            generated_project_branch("generated_projects/order_1_ab12cd", "../main")

    def test_rejects_unsafe_project_branch_name(self):
        with self.assertRaises(ValueError):
            generated_project_branch("generated_projects/../escape")


    def test_accepts_safe_nested_git_branch(self):
        self.assertEqual(validate_git_branch_name("generated-projects/order_1049_ab12cd"),
                         "generated-projects/order_1049_ab12cd")

    def test_rejects_parent_path_git_branch(self):
        for branch in ("../main", "feature/../main", "feature//main", "/main", "main/"):
            with self.subTest(branch=branch):
                with self.assertRaises(ValueError):
                    validate_git_branch_name(branch)

    def test_rejects_git_branch_path_metacharacters(self):
        for branch in ("feature?main", "feature\\\\main", "feature/.hidden", "feature/main.lock"):
            with self.subTest(branch=branch):
                with self.assertRaises(ValueError):
                    validate_git_branch_name(branch)

    def test_rejects_dot_only_filename(self):
        with self.assertRaises(ValueError):
            build_github_tree_entries("generated/order_1_x", {".": "bad"})

    def test_rejects_sensitive_secret_filenames(self):
        for filename in (
            ".env", ".env.production", "credentials.json",
            "secrets.json", "service-account.json", "private.pem",
            "private.key", "id_rsa",
        ):
            with self.subTest(filename=filename):
                with self.assertRaises(ValueError):
                    build_github_tree_entries("generated/order_1_x", {filename: "placeholder"})

    def test_allows_environment_example_file(self):
        entries = build_github_tree_entries(
            "generated/order_1_x", {".env.example": "DISCORD_TOKEN=replace-me"}
        )
        self.assertEqual(entries[0]["path"], "generated/order_1_x/.env.example")

    def test_rejects_recognizable_secret_literals_in_any_file(self):
        secret_values = (
            "ghp_" + "A" * 30,
            "gsk_" + "B" * 30,
            "sk-" + "C" * 30,
            "sk-proj-" + "P" * 30,
            "sk-ant-api03-" + "T" * 30,
            "xoxb-" + "D" * 20,
            "AKIA" + "A" * 16,
            "AIza" + "a" * 35,
            "hf_" + "E" * 30,
            "A" * 26 + "." + "b" * 8 + "." + "C" * 24,
            "-----BEGIN RSA PRIVATE KEY-----",
        )
        for secret in secret_values:
            with self.subTest(secret_prefix=secret[:8]):
                with self.assertRaisesRegex(ValueError, "схожий на секрет"):
                    build_github_tree_entries(
                        "generated/order_1_x",
                        {"config/settings.txt": "credential = " + secret},
                    )

    def test_allows_secret_environment_variable_names_and_placeholders(self):
        entries = build_github_tree_entries(
            "generated/order_1_x",
            {
                "main.py": 'token = os.getenv("DISCORD_TOKEN")',
                ".env.example": "DISCORD_TOKEN=replace-me\\nGROQ_API_KEY=your-key-here",
            },
        )
        self.assertEqual(len(entries), 2)

    def test_rejects_case_insensitive_path_collisions(self):
        with self.assertRaisesRegex(ValueError, "неоднозначний шлях"):
            build_github_tree_entries(
                "generated/order_1_x", {"Config.py": "one", "config.py": "two"}
            )

    def test_rejects_unicode_normalization_path_collisions(self):
        with self.assertRaisesRegex(ValueError, "неоднозначний шлях"):
            build_github_tree_entries(
                "generated/order_1_x", {"é.py": "one", "e" + chr(0x301) + ".py": "two"}
            )

    def test_rejects_control_characters_in_paths(self):
        with self.assertRaises(ValueError):
            build_github_tree_entries("generated/order_1_x", {"bad\\x00name.py": "bad"})

    def test_rejects_too_many_files(self):
        files = {f"file_{index}.txt": "x" for index in range(65)}
        with self.assertRaisesRegex(ValueError, "забагато файлів"):
            build_github_tree_entries("generated/order_1_x", files)

    def test_rejects_oversized_individual_file(self):
        with self.assertRaisesRegex(ValueError, "перевищує дозволений розмір"):
            build_github_tree_entries(
                "generated/order_1_x", {"large.txt": "x" * (2 * 1024 * 1024 + 1)}
            )

    def test_rejects_oversized_total_project(self):
        with self.assertRaisesRegex(ValueError, "Загальний розмір проєкту"):
            build_github_tree_entries(
                "generated/order_1_x",
                {
                    "a.txt": "a" * 1_800_000,
                    "b.txt": "b" * 1_800_000,
                    "c.txt": "c" * 1_800_000,
                },
            )

class FakeResponse:
    def __init__(self, status, payload):
        import json
        self.status = status
        self.headers = {"X-GitHub-Request-Id": "test-request"}
        self._body = json.dumps(payload)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def text(self):
        return self._body


class FakeRequest:
    def __init__(self, response):
        self.response = response

    async def __aenter__(self):
        if isinstance(self.response, BaseException):
            raise self.response
        return self.response

    async def __aexit__(self, *args):
        return False


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def _request(self, method, url, **kwargs):
        self.calls.append((method.upper(), url, kwargs))
        return FakeRequest(self.responses.pop(0))

    def get(self, url, **kwargs):
        return self._request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self._request("POST", url, **kwargs)

    def patch(self, url, **kwargs):
        return self._request("PATCH", url, **kwargs)


class GitHubAtomicPublishApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_publishes_all_files_in_one_tree_and_one_commit(self):
        from github_atomic_publish import publish_files_atomically

        session = FakeSession([
            FakeResponse(200, {"object": {"sha": "base123"}}),
            FakeResponse(200, {"tree": {"sha": "treebase"}}),
            FakeResponse(201, {"sha": "tree-new"}),
            FakeResponse(201, {"sha": "commit-new"}),
            FakeResponse(200, {"ref": "refs/heads/main"}),
        ])
        result = await publish_files_atomically(
            session, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "main", "generated/order_1",
            {"main.py": "print('ok')", "requirements.txt": "discord.py"},
            "publish complete project",
        )

        self.assertEqual(result["files"], 2)
        self.assertEqual(result["commit"], "commit-new")
        self.assertEqual(
            [call[0] for call in session.calls],
            ["GET", "GET", "POST", "POST", "PATCH"],
        )
        tree_payload = session.calls[2][2]["json"]
        self.assertEqual(len(tree_payload["tree"]), 2)
        commit_payload = session.calls[3][2]["json"]
        self.assertEqual(commit_payload["parents"], ["base123"])
        ref_payload = session.calls[4][2]["json"]
        self.assertEqual(ref_payload, {"sha": "commit-new", "force": False})


    async def test_creates_new_project_branch_only_after_complete_commit(self):
        from github_atomic_publish import publish_files_atomically

        session = FakeSession([
            FakeResponse(404, {"message": "Not Found"}),
            FakeResponse(200, {"object": {"sha": "base123"}}),
            FakeResponse(200, {"tree": {"sha": "treebase"}}),
            FakeResponse(201, {"sha": "tree-new"}),
            FakeResponse(201, {"sha": "commit-new"}),
            FakeResponse(201, {"ref": "refs/heads/generated-projects/order_1_ab12cd"}),
        ])
        result = await publish_files_atomically(
            session,
            "https://api.github.com",
            {"Authorization": "Bearer test"},
            "owner/repo",
            "generated-projects/order_1_ab12cd",
            "generated/order_1_ab12cd",
            {"main.py": "print('ok')"},
            "publish isolated project",
            create_branch_if_missing=True,
            base_branch="main",
        )

        self.assertTrue(result["branch_created"])
        self.assertEqual(result["branch"], "generated-projects/order_1_ab12cd")
        self.assertEqual(
            [call[0] for call in session.calls],
            ["GET", "GET", "GET", "POST", "POST", "POST"],
        )
        self.assertEqual(
            session.calls[-1][2]["json"],
            {
                "ref": "refs/heads/generated-projects/order_1_ab12cd",
                "sha": "commit-new",
            },
        )

    async def test_recovers_when_existing_branch_update_succeeded_but_response_failed(self):
        from github_atomic_publish import publish_files_atomically

        session = FakeSession([
            FakeResponse(200, {"object": {"sha": "base123"}}),
            FakeResponse(200, {"tree": {"sha": "treebase"}}),
            FakeResponse(201, {"sha": "tree-new"}),
            FakeResponse(201, {"sha": "commit-new"}),
            FakeResponse(500, {"message": "response lost after update"}),
            FakeResponse(200, {"object": {"sha": "commit-new"}}),
        ])
        result = await publish_files_atomically(
            session, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "main", "generated/order_2",
            {"main.py": "print('ok')"}, "publish complete project",
        )

        self.assertEqual(result["commit"], "commit-new")
        self.assertEqual(
            [call[0] for call in session.calls],
            ["GET", "GET", "POST", "POST", "PATCH", "GET"],
        )

    async def test_recovers_when_new_branch_creation_succeeded_but_response_failed(self):
        from github_atomic_publish import publish_files_atomically

        session = FakeSession([
            FakeResponse(404, {"message": "Not Found"}),
            FakeResponse(200, {"object": {"sha": "base123"}}),
            FakeResponse(200, {"tree": {"sha": "treebase"}}),
            FakeResponse(201, {"sha": "tree-new"}),
            FakeResponse(201, {"sha": "commit-new"}),
            FakeResponse(500, {"message": "response lost after create"}),
            FakeResponse(200, {"object": {"sha": "commit-new"}}),
        ])
        result = await publish_files_atomically(
            session, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "generated-projects/order_2",
            "generated/order_2", {"main.py": "print('ok')"},
            "publish complete project", create_branch_if_missing=True,
            base_branch="main",
        )

        self.assertTrue(result["branch_created"])
        self.assertEqual(result["commit"], "commit-new")
        self.assertEqual(
            [call[0] for call in session.calls],
            ["GET", "GET", "GET", "POST", "POST", "POST", "GET"],
        )

    async def test_recovers_existing_branch_after_transport_timeout_on_ref_update(self):
        from github_atomic_publish import publish_files_atomically

        session = FakeSession([
            FakeResponse(200, {"object": {"sha": "base123"}}),
            FakeResponse(200, {"tree": {"sha": "treebase"}}),
            FakeResponse(201, {"sha": "tree-new"}),
            FakeResponse(201, {"sha": "commit-new"}),
            TimeoutError("simulated network timeout after PATCH reached GitHub"),
            FakeResponse(200, {"object": {"sha": "commit-new"}}),
        ])
        result = await publish_files_atomically(
            session, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "main", "generated/order_timeout_existing",
            {"main.py": "print('ok')"}, "publish complete project",
        )

        self.assertEqual(result["commit"], "commit-new")
        self.assertEqual(
            [call[0] for call in session.calls],
            ["GET", "GET", "POST", "POST", "PATCH", "GET"],
        )

    async def test_recovers_new_branch_after_transport_timeout_on_ref_creation(self):
        from github_atomic_publish import publish_files_atomically

        session = FakeSession([
            FakeResponse(404, {"message": "Not Found"}),
            FakeResponse(200, {"object": {"sha": "base123"}}),
            FakeResponse(200, {"tree": {"sha": "treebase"}}),
            FakeResponse(201, {"sha": "tree-new"}),
            FakeResponse(201, {"sha": "commit-new"}),
            TimeoutError("simulated network timeout after POST reached GitHub"),
            FakeResponse(200, {"object": {"sha": "commit-new"}}),
        ])
        result = await publish_files_atomically(
            session, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "generated-projects/order_timeout_new",
            "generated/order_timeout_new", {"main.py": "print('ok')"},
            "publish complete project", create_branch_if_missing=True,
            base_branch="main",
        )

        self.assertTrue(result["branch_created"])
        self.assertEqual(result["commit"], "commit-new")
        self.assertEqual(
            [call[0] for call in session.calls],
            ["GET", "GET", "GET", "POST", "POST", "POST", "GET"],
        )

    async def test_uncertain_new_branch_creation_with_unavailable_readback_fails_closed(self):
        from github_atomic_publish import publish_files_atomically

        session = FakeSession([
            FakeResponse(404, {"message": "Not Found"}),
            FakeResponse(200, {"object": {"sha": "base123"}}),
            FakeResponse(200, {"tree": {"sha": "treebase"}}),
            FakeResponse(201, {"sha": "tree-new"}),
            FakeResponse(201, {"sha": "commit-new"}),
            TimeoutError("simulated lost response after branch creation"),
            TimeoutError("read-back temporarily unavailable"),
        ])

        from github_atomic_publish import GitHubPublicationOutcomeUncertain

        with self.assertRaisesRegex(GitHubPublicationOutcomeUncertain, "outcome is uncertain") as caught:
            await publish_files_atomically(
                session,
                "https://api.github.com",
                {"Authorization": "Bearer test"},
                "owner/repo",
                "generated-projects/order_4_ab12cd",
                "generated/order_4_ab12cd",
                {"main.py": "print('ok')"},
                "publish isolated project",
                create_branch_if_missing=True,
                base_branch="main",
            )

        self.assertEqual(caught.exception.expected_commit_sha, "commit-new")
        self.assertEqual(
            caught.exception.branch,
            "generated-projects/order_4_ab12cd",
        )

        self.assertEqual(
            [call[0] for call in session.calls],
            ["GET", "GET", "GET", "POST", "POST", "POST", "GET"],
        )
        self.assertEqual(
            sum(
                1 for method, url, _ in session.calls
                if method == "POST" and url.endswith("/refs")
            ),
            1,
        )

    async def test_does_not_claim_success_when_ref_still_points_elsewhere(self):
        from github_atomic_publish import publish_files_atomically

        session = FakeSession([
            FakeResponse(200, {"object": {"sha": "base123"}}),
            FakeResponse(200, {"tree": {"sha": "treebase"}}),
            FakeResponse(201, {"sha": "tree-new"}),
            FakeResponse(201, {"sha": "commit-new"}),
            FakeResponse(500, {"message": "update failed"}),
            FakeResponse(200, {"object": {"sha": "another-commit"}}),
        ])
        with self.assertRaisesRegex(RuntimeError, "requires inspection"):
            await publish_files_atomically(
                session, "https://api.github.com", {"Authorization": "Bearer test"},
                "owner/repo", "main", "generated/order_3",
                {"main.py": "print('ok')"}, "publish complete project",
            )

    async def test_does_not_create_branch_when_commit_creation_fails(self):
        from github_atomic_publish import publish_files_atomically

        session = FakeSession([
            FakeResponse(404, {"message": "Not Found"}),
            FakeResponse(200, {"object": {"sha": "base123"}}),
            FakeResponse(200, {"tree": {"sha": "treebase"}}),
            FakeResponse(201, {"sha": "tree-new"}),
            FakeResponse(422, {"message": "commit rejected"}),
        ])
        with self.assertRaises(RuntimeError):
            await publish_files_atomically(
                session,
                "https://api.github.com",
                {"Authorization": "Bearer test"},
                "owner/repo",
                "generated-projects/order_1_ab12cd",
                "generated/order_1_ab12cd",
                {"main.py": "print('ok')"},
                "publish isolated project",
                create_branch_if_missing=True,
                base_branch="main",
            )

        self.assertEqual(
            [call[0] for call in session.calls],
            ["GET", "GET", "GET", "POST", "POST"],
        )

    async def test_stops_before_commit_and_ref_update_if_tree_creation_fails(self):
        from github_atomic_publish import publish_files_atomically

        session = FakeSession([
            FakeResponse(200, {"object": {"sha": "base123"}}),
            FakeResponse(200, {"tree": {"sha": "treebase"}}),
            FakeResponse(422, {"message": "tree rejected"}),
        ])
        with self.assertRaises(RuntimeError):
            await publish_files_atomically(
                session, "https://api.github.com", {"Authorization": "Bearer test"},
                "owner/repo", "main", "generated/order_1",
                {"main.py": "print('ok')"}, "publish complete project",
            )

        self.assertEqual([call[0] for call in session.calls], ["GET", "GET", "POST"])


if __name__ == "__main__":
    unittest.main()


class GitHubReadOnlyRefVerificationTests(unittest.IsolatedAsyncioTestCase):
    def repository_access(self):
        return [
            FakeResponse(200, {"full_name": "owner/repo", "default_branch": "main"}),
            FakeResponse(200, {"object": {"sha": "c" * 40}}),
        ]

    async def test_exact_commit_match_confirms_repo_and_contents_access_with_get_only(self):
        from github_atomic_publish import verify_branch_commit_read_only

        expected = "a" * 40
        session = FakeSession(self.repository_access() + [
            FakeResponse(200, {"object": {"sha": expected}}),
        ])
        result = await verify_branch_commit_read_only(
            session, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "generated-projects/order_1", expected,
        )

        self.assertTrue(result)
        self.assertEqual([call[0] for call in session.calls], ["GET", "GET", "GET"])
        self.assertTrue(session.calls[0][1].endswith("/repos/owner/repo"))
        self.assertTrue(session.calls[1][1].endswith("/git/ref/heads/main"))
        self.assertTrue(session.calls[2][1].endswith(
            "/git/ref/heads/generated-projects/order_1"
        ))
        self.assertTrue(all("json" not in call[2] for call in session.calls))

    async def test_different_commit_is_a_non_match_without_writes(self):
        from github_atomic_publish import verify_branch_commit_read_only

        session = FakeSession(self.repository_access() + [
            FakeResponse(200, {"object": {"sha": "b" * 40}}),
        ])
        result = await verify_branch_commit_read_only(
            session, "https://api.github.com", {},
            "owner/repo", "main", "a" * 40,
        )

        self.assertFalse(result)
        self.assertEqual([call[0] for call in session.calls], ["GET", "GET", "GET"])

    async def test_missing_branch_is_a_non_match_only_after_contents_access_is_confirmed(self):
        from github_atomic_publish import verify_branch_commit_read_only

        session = FakeSession(self.repository_access() + [
            FakeResponse(404, {"message": "Not Found"}),
        ])
        result = await verify_branch_commit_read_only(
            session, "https://api.github.com", {},
            "owner/repo", "missing-branch", "a" * 40,
        )

        self.assertFalse(result)
        self.assertEqual([call[0] for call in session.calls], ["GET", "GET", "GET"])

    async def test_inaccessible_private_repository_404_fails_closed(self):
        from github_atomic_publish import verify_branch_commit_read_only

        session = FakeSession([FakeResponse(404, {"message": "Not Found"})])
        with self.assertRaisesRegex(RuntimeError, "repository access could not be confirmed"):
            await verify_branch_commit_read_only(
                session, "https://api.github.com", {},
                "owner/private-repo", "main", "a" * 40,
            )
        self.assertEqual([call[0] for call in session.calls], ["GET"])

    async def test_missing_contents_permission_fails_closed(self):
        from github_atomic_publish import verify_branch_commit_read_only

        session = FakeSession([
            FakeResponse(200, {"full_name": "owner/private-repo", "default_branch": "main"}),
            FakeResponse(404, {"message": "Not Found"}),
        ])
        with self.assertRaisesRegex(RuntimeError, "contents read access could not be confirmed"):
            await verify_branch_commit_read_only(
                session, "https://api.github.com", {},
                "owner/private-repo", "generated-projects/order_1", "a" * 40,
            )
        self.assertEqual([call[0] for call in session.calls], ["GET", "GET"])

    async def test_repository_access_api_failure_fails_closed(self):
        from github_atomic_publish import verify_branch_commit_read_only

        session = FakeSession([FakeResponse(503, {"message": "Unavailable"})])
        with self.assertRaisesRegex(RuntimeError, "HTTP 503"):
            await verify_branch_commit_read_only(
                session, "https://api.github.com", {},
                "owner/repo", "main", "a" * 40,
            )
        self.assertEqual([call[0] for call in session.calls], ["GET"])

    async def test_ref_api_failure_fails_closed(self):
        from github_atomic_publish import verify_branch_commit_read_only

        session = FakeSession(self.repository_access() + [
            FakeResponse(503, {"message": "Unavailable"}),
        ])
        with self.assertRaisesRegex(RuntimeError, "HTTP 503"):
            await verify_branch_commit_read_only(
                session, "https://api.github.com", {},
                "owner/repo", "main", "a" * 40,
            )
        self.assertEqual([call[0] for call in session.calls], ["GET", "GET", "GET"])

    async def test_invalid_expected_sha_is_rejected_before_network(self):
        from github_atomic_publish import verify_branch_commit_read_only

        session = FakeSession([])
        with self.assertRaises(ValueError):
            await verify_branch_commit_read_only(
                session, "https://api.github.com", {},
                "owner/repo", "main", "not-a-sha",
            )
        self.assertEqual(session.calls, [])
