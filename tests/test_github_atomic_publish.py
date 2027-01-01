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

    def test_rejects_paths_disallowed_by_qa_artifact_policy(self):
        invalid_paths = (
            "folder/CON.txt",
            "folder/PRN",
            "folder/AUX.log",
            "folder/NUL",
            "folder/COM1.txt",
            "folder/LPT9",
            "folder/trailing./file.py",
            "folder/trailing /file.py",
            "folder/stream:name.py",
            "folder/control\x01name.py",
            "folder/delete\x7fname.py",
            "cafe\u0301.py",
        )
        for filename in invalid_paths:
            with self.subTest(filename=filename):
                with self.assertRaises(ValueError):
                    build_github_tree_entries(
                        "generated/order_1_x", {filename: "bad"}
                    )

    def test_rejects_non_text_content(self):
        with self.assertRaises(ValueError):
            build_github_tree_entries("generated_projects/order_1_x", {"main.py": b"bytes"})

    def test_rejects_mixed_filename_key_types_before_sorting(self):
        with self.assertRaises(ValueError):
            build_github_tree_entries(
                "generated_projects/order_1_x",
                {"main.py": "ok", 7: "not a path"},
            )

    def test_rejects_unicode_format_controls_and_invalid_surrogates(self):
        for filename in ("main\u202e.py", "bad\ud800.py"):
            with self.subTest(filename=repr(filename)):
                with self.assertRaises(ValueError):
                    build_github_tree_entries(
                        "generated_projects/order_1_x", {filename: "bad"}
                    )

    def test_enforces_file_count_path_and_per_file_size_limits(self):
        with self.assertRaisesRegex(ValueError, "забагато файлів"):
            build_github_tree_entries(
                "generated/order_1_x",
                {f"file_{index}.py": "x" for index in range(501)},
            )
        with self.assertRaises(ValueError):
            build_github_tree_entries(
                "generated/order_1_x", {"a" * 1025: "x"}
            )
        with self.assertRaisesRegex(ValueError, "перевищує допустимий розмір"):
            build_github_tree_entries(
                "generated/order_1_x", {"main.py": "x" * (1024 * 1024 + 1)}
            )

    def test_enforces_total_project_size_limit(self):
        files = {f"file_{index}.py": "x" * (1024 * 1024) for index in range(9)}
        with self.assertRaisesRegex(ValueError, "Загальний розмір"):
            build_github_tree_entries("generated/order_1_x", files)

    def test_rejects_invalid_project_root(self):
        with self.assertRaises(ValueError):
            build_github_tree_entries("../outside", {"main.py": "bad"})

    def test_rejects_dot_only_project_root(self):
        with self.assertRaises(ValueError):
            build_github_tree_entries(".", {"main.py": "bad"})

    def test_rejects_root_format_controls_surrogates_and_oversized_paths(self):
        for root in ("generated\u202e/order_1_x", "generated/" + ("x" * 1024), "generated/\ud800"):
            with self.subTest(root=repr(root)):
                with self.assertRaises(ValueError):
                    build_github_tree_entries(root, {"main.py": "bad"})

    def test_enforces_full_path_length_including_project_root(self):
        root = "generated/" + ("x" * 500)
        with self.assertRaisesRegex(ValueError, "Шлях файлу"):
            build_github_tree_entries(root, {"y" * 511 + ".py": "ok"})

    def test_rejects_windows_separator_in_project_root(self):
        with self.assertRaises(ValueError):
            build_github_tree_entries("generated_projects\\\\order_1_x", {"main.py": "bad"})



    def test_rejects_case_collisions_and_casefolded_parent_conflicts(self):
        for files in (
            {"Readme.md": "one", "README.md": "two"},
            {"Config.py": "file", "config.py/settings.json": "{}"},
            {"config.py/settings.json": "{}", "CONFIG.PY": "file"},
        ):
            with self.subTest(files=files):
                with self.assertRaises(ValueError):
                    build_github_tree_entries("generated/order_1_x", files)

    def test_rejects_unsafe_project_root_segments(self):
        for root in (
            "generated/CON",
            "generated/trailing.",
            "generated/trailing ",
            "generated/stream:name",
            "generated/cafe\u0301",
        ):
            with self.subTest(root=root):
                with self.assertRaises(ValueError):
                    build_github_tree_entries(root, {"main.py": "pass"})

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

    def test_generated_branch_rejects_unsafe_project_root_segments(self):
        for root in (
            "generated/CON",
            "generated/trailing.",
            "generated/trailing ",
            "generated/stream:name",
            "generated/cafe\u0301",
        ):
            with self.subTest(root=root):
                with self.assertRaises(ValueError):
                    generated_project_branch(root)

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
    async def test_rejects_invalid_commit_message_before_api_calls(self):
        from github_atomic_publish import publish_files_atomically

        for message in (" ", "x" * 501, None, "release\u202e malicious"):
            with self.subTest(message=repr(message)):
                session = FakeSession([])
                with self.assertRaisesRegex(ValueError, "(?i)повідомлення коміту"):
                    await publish_files_atomically(
                        session, "https://api.github.com", {"Authorization": "Bearer test"},
                        "owner/repo", "main", "generated/order_1",
                        {"main.py": "print('ok')"}, message,
                    )
                self.assertEqual(session.calls, [])

    async def test_rejects_unsafe_api_destinations_and_repository_paths(self):
        from github_atomic_publish import publish_files_atomically

        invalid_urls = (
            "http://api.github.com",
            "https://user:secret@api.github.com",
            "https://api.github.com?redirect=evil",
            "https://api.github.com/../evil",
            "https://api.github.com#fragment",
        )
        for api_url in invalid_urls:
            with self.subTest(api_url=api_url):
                session = FakeSession([])
                with self.assertRaises(ValueError):
                    await publish_files_atomically(
                        session, api_url, {"Authorization": "Bearer test"},
                        "owner/repo", "main", "generated/order_1",
                        {"main.py": "print('ok')"}, "safe commit",
                    )
                self.assertEqual(session.calls, [])

        for invalid_repo in ("owner/../repo", "../repo", "owner/.."):
            with self.subTest(repo=invalid_repo):
                session = FakeSession([])
                with self.assertRaisesRegex(ValueError, "шлях репозиторію"):
                    await publish_files_atomically(
                        session, "https://api.github.com", {"Authorization": "Bearer test"},
                        invalid_repo, "main", "generated/order_1",
                        {"main.py": "print('ok')"}, "safe commit",
                    )
                self.assertEqual(session.calls, [])

    async def test_rejects_malformed_or_ambiguous_request_headers_before_api_calls(self):
        from github_atomic_publish import publish_files_atomically

        invalid_headers = (
            {"Authorization": "Bearer test" + chr(13) + chr(10) + "X-Evil: yes"},
            {"Authorization": "Bearer test", "authorization": "Bearer other"},
            {"Authorization": "токен"},
            {"Authorization": "x" * 8193},
        )
        for headers in invalid_headers:
            with self.subTest(headers=repr(headers)[:80]):
                session = FakeSession([])
                with self.assertRaises(ValueError):
                    await publish_files_atomically(
                        session, "https://api.github.com", headers,
                        "owner/repo", "main", "generated/order_1",
                        {"main.py": "print('ok')"}, "safe commit",
                    )
                self.assertEqual(session.calls, [])

    async def test_snapshots_request_headers_before_first_network_await(self):
        from github_atomic_publish import publish_files_atomically

        headers = {"Authorization": "Bearer original"}
        class MutatingSession(FakeSession):
            def _request(inner_self, method, url, **kwargs):
                if not inner_self.calls:
                    headers["Authorization"] = "Bearer mutated"
                return super(MutatingSession, inner_self)._request(method, url, **kwargs)

        session = MutatingSession([
            FakeResponse(200, {"object": {"sha": "base123"}}),
            FakeResponse(200, {"tree": {"sha": "treebase"}}),
            FakeResponse(201, {"sha": "tree-new"}),
            FakeResponse(201, {"sha": "commit-new"}),
            FakeResponse(200, {"ref": "refs/heads/main"}),
        ])
        await publish_files_atomically(
            session, "https://api.github.com", headers,
            "owner/repo", "main", "generated/order_1",
            {"main.py": "print('ok')"}, "safe commit",
        )
        self.assertEqual(headers["Authorization"], "Bearer mutated")
        self.assertTrue(all(
            call[2]["headers"]["Authorization"] == "Bearer original"
            for call in session.calls
        ))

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
        self.assertTrue(all(call[2]["allow_redirects"] is False for call in session.calls))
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

    async def test_creates_clean_orphan_project_branch_without_inheriting_base_tree(self):
        from github_atomic_publish import publish_files_atomically

        session = FakeSession([
            FakeResponse(404, {"message": "Not Found"}),
            FakeResponse(201, {"sha": "tree-clean"}),
            FakeResponse(201, {"sha": "commit-root"}),
            FakeResponse(201, {"ref": "refs/heads/generated-projects/order_1_ab12cd"}),
        ])
        result = await publish_files_atomically(
            session,
            "https://api.github.com",
            {"Authorization": "Bearer test"},
            "owner/repo",
            "generated-projects/order_1_ab12cd",
            "generated_projects/order_1_ab12cd",
            {"main.py": "print('isolated')", "requirements.txt": "discord.py"},
            "publish isolated project",
            create_branch_if_missing=True,
            orphan_new_branch=True,
        )

        self.assertTrue(result["branch_created"])
        self.assertEqual(result["commit"], "commit-root")
        self.assertEqual(
            [call[0] for call in session.calls],
            ["GET", "POST", "POST", "POST"],
        )
        tree_payload = session.calls[1][2]["json"]
        self.assertNotIn("base_tree", tree_payload)
        self.assertEqual(
            [entry["path"] for entry in tree_payload["tree"]],
            [
                "generated_projects/order_1_ab12cd/main.py",
                "generated_projects/order_1_ab12cd/requirements.txt",
            ],
        )
        commit_payload = session.calls[2][2]["json"]
        self.assertNotIn("parents", commit_payload)
        self.assertEqual(commit_payload["tree"], "tree-clean")

    async def test_refuses_to_reuse_existing_branch_in_orphan_mode(self):
        from github_atomic_publish import publish_files_atomically

        session = FakeSession([
            FakeResponse(200, {"object": {"sha": "existing-commit"}}),
        ])
        with self.assertRaisesRegex(RuntimeError, "Ізольована гілка проєкту вже існує"):
            await publish_files_atomically(
                session,
                "https://api.github.com",
                {"Authorization": "Bearer test"},
                "owner/repo",
                "generated-projects/order_1_ab12cd",
                "generated_projects/order_1_ab12cd",
                {"main.py": "print('isolated')"},
                "publish isolated project",
                create_branch_if_missing=True,
                orphan_new_branch=True,
            )
        self.assertEqual([call[0] for call in session.calls], ["GET"])

    async def test_orphan_mode_requires_new_branch_creation(self):
        from github_atomic_publish import publish_files_atomically

        session = FakeSession([])
        with self.assertRaisesRegex(ValueError, "Ізольована публікація"):
            await publish_files_atomically(
                session,
                "https://api.github.com",
                {"Authorization": "Bearer test"},
                "owner/repo",
                "generated-projects/order_1_ab12cd",
                "generated_projects/order_1_ab12cd",
                {"main.py": "print('isolated')"},
                "publish isolated project",
                orphan_new_branch=True,
            )
        self.assertEqual(session.calls, [])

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
