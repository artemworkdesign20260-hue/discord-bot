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
            FakeResponse(200, {"object": {"sha": "commit-new"}}),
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
            ["GET", "GET", "POST", "POST", "PATCH", "GET"],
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
            FakeResponse(200, {"object": {"sha": "commit-new"}}),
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
            ["GET", "GET", "GET", "POST", "POST", "POST", "GET"],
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

    async def test_cancellation_during_ref_write_propagates_without_readback(self):
        import asyncio
        from github_atomic_publish import publish_files_atomically

        # The provider may have accepted the ref write before the client task
        # is cancelled. Cancellation is not proof that the write had no effect.
        session = FakeSession([
            FakeResponse(200, {"object": {"sha": "base123"}}),
            FakeResponse(200, {"tree": {"sha": "treebase"}}),
            FakeResponse(201, {"sha": "tree-new"}),
            FakeResponse(201, {"sha": "commit-new"}),
            asyncio.CancelledError(),
        ])

        with self.assertRaises(asyncio.CancelledError):
            await publish_files_atomically(
                session, "https://api.github.com",
                {"Authorization": "Bearer test"}, "owner/repo", "main",
                "generated/order_cancelled",
                {"main.py": "print('ok')"}, "publish complete project",
            )

        # No read-back is attempted after cancellation; recovery must be owned
        # by a successor/reconciler, not by assuming the cancelled sender stopped.
        self.assertEqual(
            [call[0] for call in session.calls],
            ["GET", "GET", "POST", "POST", "PATCH"],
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


    def test_publish_fingerprint_is_independent_of_input_file_order(self):
        from github_atomic_publish import github_publish_fingerprint

        kwargs = (
            "owner/repo", "generated-projects/order_1_ab12cd",
            "generated_projects/order_1_ab12cd",
        )
        first = github_publish_fingerprint(
            *kwargs, {"main.py": "print('ok')", "requirements.txt": "discord.py"},
            "publish order 1", "a" * 40,
        )
        second = github_publish_fingerprint(
            *kwargs, {"requirements.txt": "discord.py", "main.py": "print('ok')"},
            "publish order 1", "a" * 40,
        )
        self.assertEqual(first, second)
        self.assertRegex(first, r"^sha256:[0-9a-f]{64}$")

    def test_publish_fingerprint_changes_when_any_file_content_changes(self):
        from github_atomic_publish import github_publish_fingerprint

        common = (
            "owner/repo", "generated-projects/order_1_ab12cd",
            "generated_projects/order_1_ab12cd",
        )
        first = github_publish_fingerprint(
            *common, {"main.py": "print('one')"}, "publish", "a" * 40,
        )
        changed = github_publish_fingerprint(
            *common, {"main.py": "print('two')"}, "publish", "a" * 40,
        )
        self.assertNotEqual(first, changed)

    def test_publish_fingerprint_binds_repository_branch_root_base_and_message(self):
        from github_atomic_publish import github_publish_fingerprint

        files = {"main.py": "print('ok')"}
        baseline = github_publish_fingerprint(
            "owner/repo", "generated/order_1", "generated/order_1",
            files, "publish", "a" * 40,
        )
        variants = [
            ("other/repo", "generated/order_1", "generated/order_1", files, "publish", "a" * 40),
            ("owner/repo", "generated/order_2", "generated/order_1", files, "publish", "a" * 40),
            ("owner/repo", "generated/order_1", "generated/order_2", files, "publish", "a" * 40),
            ("owner/repo", "generated/order_1", "generated/order_1", files, "other message", "a" * 40),
            ("owner/repo", "generated/order_1", "generated/order_1", files, "publish", "b" * 40),
        ]
        for args in variants:
            with self.subTest(args=args[:3]):
                self.assertNotEqual(baseline, github_publish_fingerprint(*args))

    def test_publish_fingerprint_rejects_invalid_base_sha_and_file_manifest(self):
        from github_atomic_publish import github_publish_fingerprint

        with self.assertRaises(ValueError):
            github_publish_fingerprint(
                "owner/repo", "generated/order_1", "generated/order_1",
                {"main.py": "ok"}, "publish", "not-a-sha",
            )
        with self.assertRaises(ValueError):
            github_publish_fingerprint(
                "owner/repo", "generated/order_1", "generated/order_1",
                {"../main.py": "bad"}, "publish", "a" * 40,
            )


    def test_publish_fingerprint_rejects_non_string_file_names_cleanly(self):
        from github_atomic_publish import github_publish_fingerprint

        with self.assertRaisesRegex(ValueError, "Назва файлу"):
            github_publish_fingerprint(
                "owner/repo", "generated/order_1", "generated/order_1",
                {1: "not a path", "main.py": "print('ok')"},
                "publish", "a" * 40,
            )



    async def test_reads_back_existing_branch_after_successful_ref_update(self):
        from github_atomic_publish import publish_files_atomically

        session = FakeSession([
            FakeResponse(200, {"object": {"sha": "base123"}}),
            FakeResponse(200, {"tree": {"sha": "treebase"}}),
            FakeResponse(201, {"sha": "tree-new"}),
            FakeResponse(201, {"sha": "commit-new"}),
            FakeResponse(200, {"object": {"sha": "commit-new"}}),
            FakeResponse(200, {"object": {"sha": "commit-new"}}),
        ])
        result = await publish_files_atomically(
            session, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "main", "generated/order_readback",
            {"main.py": "print('ok')"}, "publish complete project",
        )
        self.assertEqual(result["commit"], "commit-new")
        self.assertEqual(
            [call[0] for call in session.calls],
            ["GET", "GET", "POST", "POST", "PATCH", "GET"],
        )

    async def test_successful_ref_response_with_wrong_readback_fails_closed(self):
        from github_atomic_publish import publish_files_atomically

        session = FakeSession([
            FakeResponse(200, {"object": {"sha": "base123"}}),
            FakeResponse(200, {"tree": {"sha": "treebase"}}),
            FakeResponse(201, {"sha": "tree-new"}),
            FakeResponse(201, {"sha": "commit-new"}),
            FakeResponse(200, {"object": {"sha": "commit-new"}}),
            FakeResponse(200, {"object": {"sha": "another-commit"}}),
        ])
        with self.assertRaisesRegex(RuntimeError, "read-back did not confirm"):
            await publish_files_atomically(
                session, "https://api.github.com", {"Authorization": "Bearer test"},
                "owner/repo", "main", "generated/order_readback_mismatch",
                {"main.py": "print('ok')"}, "publish complete project",
            )
        self.assertEqual(
            [call[0] for call in session.calls],
            ["GET", "GET", "POST", "POST", "PATCH", "GET"],
        )

    async def test_successful_ref_response_with_failed_readback_fails_closed(self):
        from github_atomic_publish import publish_files_atomically

        session = FakeSession([
            FakeResponse(200, {"object": {"sha": "base123"}}),
            FakeResponse(200, {"tree": {"sha": "treebase"}}),
            FakeResponse(201, {"sha": "tree-new"}),
            FakeResponse(201, {"sha": "commit-new"}),
            FakeResponse(200, {"ref": "refs/heads/main"}),
            FakeResponse(503, {"message": "temporarily unavailable"}),
        ])
        with self.assertRaisesRegex(RuntimeError, "read-back failed"):
            await publish_files_atomically(
                session, "https://api.github.com", {"Authorization": "Bearer test"},
                "owner/repo", "main", "generated/order_readback_error",
                {"main.py": "print('ok')"}, "publish complete project",
            )
        self.assertEqual(
            [call[0] for call in session.calls],
            ["GET", "GET", "POST", "POST", "PATCH", "GET"],
        )

    async def test_cancellation_during_successful_ref_readback_propagates(self):
        import asyncio
        from github_atomic_publish import publish_files_atomically

        session = FakeSession([
            FakeResponse(200, {"object": {"sha": "base123"}}),
            FakeResponse(200, {"tree": {"sha": "treebase"}}),
            FakeResponse(201, {"sha": "tree-new"}),
            FakeResponse(201, {"sha": "commit-new"}),
            FakeResponse(200, {"ref": "refs/heads/main"}),
            asyncio.CancelledError(),
        ])
        with self.assertRaises(asyncio.CancelledError):
            await publish_files_atomically(
                session, "https://api.github.com", {"Authorization": "Bearer test"},
                "owner/repo", "main", "generated/order_readback_cancelled",
                {"main.py": "print('ok')"}, "publish complete project",
            )
        self.assertEqual(
            [call[0] for call in session.calls],
            ["GET", "GET", "POST", "POST", "PATCH", "GET"],
        )


class PreparedGitHubPublishTests(unittest.IsolatedAsyncioTestCase):
    async def test_prepare_is_read_only_and_freezes_exact_base_identity(self):
        from github_atomic_publish import prepare_github_publish

        base_sha = "a" * 40
        tree_sha = "b" * 40
        session = FakeSession([
            FakeResponse(200, {"object": {"sha": base_sha}}),
            FakeResponse(200, {"tree": {"sha": tree_sha}}),
        ])
        plan = await prepare_github_publish(
            session, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "generated/order_50", "generated/order_50",
            {"main.py": "print('prepared')"}, "publish prepared project",
        )
        self.assertEqual([call[0] for call in session.calls], ["GET", "GET"])
        self.assertEqual(plan.base_commit_sha, base_sha)
        self.assertEqual(plan.base_tree_sha, tree_sha)
        self.assertEqual(plan.base_branch, "generated/order_50")
        self.assertTrue(plan.branch_exists)
        self.assertRegex(plan.request_fingerprint, r"^sha256:[0-9a-f]{64}$")
        with self.assertRaises((AttributeError, TypeError)):
            plan.base_commit_sha = "c" * 40

    async def test_publish_submits_captured_base_without_preflight_reads(self):
        from github_atomic_publish import prepare_github_publish, publish_prepared_github_plan

        base_sha = "a" * 40
        base_tree = "b" * 40
        prepare_session = FakeSession([
            FakeResponse(200, {"object": {"sha": base_sha}}),
            FakeResponse(200, {"tree": {"sha": base_tree}}),
        ])
        plan = await prepare_github_publish(
            prepare_session, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "main", "generated/order_51",
            {"main.py": "print('exact base')"}, "publish exact base",
        )

        tree_sha = "c" * 40
        commit_sha = "d" * 40
        submit_session = FakeSession([
            FakeResponse(201, {"sha": tree_sha}),
            FakeResponse(201, {"sha": commit_sha}),
            FakeResponse(200, {"ref": "refs/heads/main"}),
            FakeResponse(200, {"object": {"sha": commit_sha}}),
            FakeResponse(200, {
                "parents": [{"sha": base_sha}],
                "tree": {"sha": tree_sha},
            }),
            FakeResponse(200, {
                "truncated": False,
                "tree": [{
                    "path": "generated/order_51/main.py",
                    "mode": "100644",
                    "type": "blob",
                    "sha": "38f7097ce7a47faf0c3d6cdc726c68817e1064b7",
                }],
            }),
        ])
        result = await publish_prepared_github_plan(
            submit_session, "https://api.github.com",
            {"Authorization": "Bearer test"}, plan,
        )
        self.assertEqual(
            [call[0] for call in submit_session.calls],
            ["POST", "POST", "PATCH", "GET", "GET", "GET"],
        )
        self.assertEqual(submit_session.calls[-1][1], "https://api.github.com/repos/owner/repo/git/trees/" + tree_sha + "?recursive=1")
        self.assertEqual(submit_session.calls[0][2]["json"]["base_tree"], base_tree)
        self.assertEqual(submit_session.calls[1][2]["json"]["parents"], [base_sha])
        self.assertEqual(result["commit"], commit_sha)
        self.assertEqual(result["base_commit"], base_sha)

    async def test_prepare_missing_branch_captures_base_branch_without_writes(self):
        from github_atomic_publish import prepare_github_publish

        base_sha = "e" * 40
        tree_sha = "f" * 40
        session = FakeSession([
            FakeResponse(404, {"message": "Not Found"}),
            FakeResponse(200, {"object": {"sha": base_sha}}),
            FakeResponse(200, {"tree": {"sha": tree_sha}}),
        ])
        plan = await prepare_github_publish(
            session, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "generated-projects/order_52", "generated/order_52",
            {"main.py": "print('new')"}, "publish new project",
            create_branch_if_missing=True, base_branch="main",
        )
        self.assertFalse(plan.branch_exists)
        self.assertEqual(plan.base_branch, "main")
        self.assertEqual(plan.base_commit_sha, base_sha)
        self.assertEqual([call[0] for call in session.calls], ["GET", "GET", "GET"])



    async def test_fingerprint_rejects_malformed_captured_base_metadata(self):
        from github_atomic_publish import github_publish_fingerprint

        args = (
            "owner/repo", "main", "generated/order_53",
            {"main.py": "print('x')"}, "publish", "a" * 40,
        )
        with self.assertRaises(ValueError):
            github_publish_fingerprint(*args, base_branch="main", base_tree_sha="not-a-sha", branch_exists=True)
        with self.assertRaises(ValueError):
            github_publish_fingerprint(*args, base_branch="main", base_tree_sha="b" * 40, branch_exists="yes")
        with self.assertRaises(ValueError):
            github_publish_fingerprint(*args, base_branch="main", branch_exists=True)
        with self.assertRaises(ValueError):
            github_publish_fingerprint(*args, base_tree_sha="b" * 40, branch_exists=True)
        with self.assertRaises(ValueError):
            github_publish_fingerprint(*args, branch_exists=True)
        with self.assertRaises(ValueError):
            github_publish_fingerprint(
                *args, base_branch="other", base_tree_sha="b" * 40, branch_exists=True
            )
        with self.assertRaises(ValueError):
            github_publish_fingerprint(
                *args, base_branch="main", base_tree_sha="b" * 40, branch_exists=False
            )

    async def test_prepared_publisher_cancellation_at_ref_write_stops_without_retry(self):
        import asyncio
        from github_atomic_publish import prepare_github_publish, publish_prepared_github_plan

        prepare_session = FakeSession([
            FakeResponse(200, {"object": {"sha": "a" * 40}}),
            FakeResponse(200, {"tree": {"sha": "b" * 40}}),
        ])
        plan = await prepare_github_publish(
            prepare_session, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "main", "generated/order_55",
            {"main.py": "print('cancel')"}, "publish",
        )
        submit_session = FakeSession([
            FakeResponse(201, {"sha": "c" * 40}),
            FakeResponse(201, {"sha": "d" * 40}),
            asyncio.CancelledError(),
        ])
        with self.assertRaises(asyncio.CancelledError):
            await publish_prepared_github_plan(
                submit_session, "https://api.github.com",
                {"Authorization": "Bearer test"}, plan,
            )
        self.assertEqual(
            [call[0] for call in submit_session.calls],
            ["POST", "POST", "PATCH"],
        )

    async def test_prepared_publisher_does_not_confirm_wrong_ref_head(self):
        from github_atomic_publish import prepare_github_publish, publish_prepared_github_plan

        prepare_session = FakeSession([
            FakeResponse(200, {"object": {"sha": "a" * 40}}),
            FakeResponse(200, {"tree": {"sha": "b" * 40}}),
        ])
        plan = await prepare_github_publish(
            prepare_session, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "main", "generated/order_56",
            {"main.py": "print('mismatch')"}, "publish",
        )
        submit_session = FakeSession([
            FakeResponse(201, {"sha": "c" * 40}),
            FakeResponse(201, {"sha": "d" * 40}),
            FakeResponse(200, {"ref": "refs/heads/main"}),
            FakeResponse(200, {"object": {"sha": "e" * 40}}),
        ])
        with self.assertRaisesRegex(RuntimeError, "Ledger reconciliation"):
            await publish_prepared_github_plan(
                submit_session, "https://api.github.com",
                {"Authorization": "Bearer test"}, plan,
            )
        self.assertEqual(
            [call[0] for call in submit_session.calls],
            ["POST", "POST", "PATCH", "GET"],
        )

    async def test_prepared_publisher_rejects_unknown_fingerprint_version_before_writes(self):
        from dataclasses import replace
        from github_atomic_publish import prepare_github_publish, publish_prepared_github_plan

        session = FakeSession([
            FakeResponse(200, {"object": {"sha": "a" * 40}}),
            FakeResponse(200, {"tree": {"sha": "b" * 40}}),
        ])
        plan = await prepare_github_publish(
            session, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "main", "generated/order_54",
            {"main.py": "print('x')"}, "publish",
        )
        submit_session = FakeSession([])
        with self.assertRaisesRegex(ValueError, "fingerprint version"):
            await publish_prepared_github_plan(
                submit_session, "https://api.github.com",
                {"Authorization": "Bearer test"},
                replace(plan, fingerprint_version="github-publish-v999"),
            )
        self.assertEqual(submit_session.calls, [])


    async def test_prepared_publisher_rejects_commit_with_wrong_parent(self):
        from github_atomic_publish import prepare_github_publish, publish_prepared_github_plan

        base_sha = "a" * 40
        tree_sha = "c" * 40
        prepare = FakeSession([
            FakeResponse(200, {"object": {"sha": base_sha}}),
            FakeResponse(200, {"tree": {"sha": "b" * 40}}),
        ])
        plan = await prepare_github_publish(
            prepare, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "main", "generated/order_57",
            {"main.py": "print('wrong parent')"}, "publish",
        )
        submit = FakeSession([
            FakeResponse(201, {"sha": tree_sha}),
            FakeResponse(201, {"sha": "d" * 40}),
            FakeResponse(200, {"ref": "refs/heads/main"}),
            FakeResponse(200, {"object": {"sha": "d" * 40}}),
            FakeResponse(200, {
                "parents": [{"sha": "e" * 40}],
                "tree": {"sha": tree_sha},
            }),
        ])
        with self.assertRaisesRegex(RuntimeError, "captured parent and tree"):
            await publish_prepared_github_plan(
                submit, "https://api.github.com", {"Authorization": "Bearer test"}, plan,
            )
        self.assertEqual([call[0] for call in submit.calls], ["POST", "POST", "PATCH", "GET", "GET"])

    async def test_prepared_publisher_rejects_tree_with_wrong_blob_content(self):
        from github_atomic_publish import prepare_github_publish, publish_prepared_github_plan

        base_sha = "a" * 40
        tree_sha = "c" * 40
        commit_sha = "d" * 40
        prepare = FakeSession([
            FakeResponse(200, {"object": {"sha": base_sha}}),
            FakeResponse(200, {"tree": {"sha": "b" * 40}}),
        ])
        plan = await prepare_github_publish(
            prepare, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "main", "generated/order_58",
            {"main.py": "print('expected')"}, "publish",
        )
        submit = FakeSession([
            FakeResponse(201, {"sha": tree_sha}),
            FakeResponse(201, {"sha": commit_sha}),
            FakeResponse(200, {"ref": "refs/heads/main"}),
            FakeResponse(200, {"object": {"sha": commit_sha}}),
            FakeResponse(200, {
                "parents": [{"sha": base_sha}],
                "tree": {"sha": tree_sha},
            }),
            FakeResponse(200, {
                "truncated": False,
                "tree": [{
                    "path": "generated/order_58/main.py",
                    "mode": "100644",
                    "type": "blob",
                    "sha": "0" * 40,
                }],
            }),
        ])
        with self.assertRaisesRegex(RuntimeError, "exact generated file manifest"):
            await publish_prepared_github_plan(
                submit, "https://api.github.com", {"Authorization": "Bearer test"}, plan,
            )
        self.assertEqual(
            [call[0] for call in submit.calls],
            ["POST", "POST", "PATCH", "GET", "GET", "GET"],
        )


    async def test_prepared_publisher_rejects_truncated_recursive_tree(self):
        from github_atomic_publish import prepare_github_publish, publish_prepared_github_plan

        base_sha = "a" * 40
        tree_sha = "c" * 40
        commit_sha = "d" * 40
        prepare = FakeSession([
            FakeResponse(200, {"object": {"sha": base_sha}}),
            FakeResponse(200, {"tree": {"sha": "b" * 40}}),
        ])
        plan = await prepare_github_publish(
            prepare, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "main", "generated/order_59",
            {"main.py": "print('truncated')"}, "publish",
        )
        submit = FakeSession([
            FakeResponse(201, {"sha": tree_sha}),
            FakeResponse(201, {"sha": commit_sha}),
            FakeResponse(200, {"ref": "refs/heads/main"}),
            FakeResponse(200, {"object": {"sha": commit_sha}}),
            FakeResponse(200, {
                "parents": [{"sha": base_sha}],
                "tree": {"sha": tree_sha},
            }),
            FakeResponse(200, {"truncated": True, "tree": []}),
        ])
        with self.assertRaisesRegex(RuntimeError, "read-back was incomplete"):
            await publish_prepared_github_plan(
                submit, "https://api.github.com",
                {"Authorization": "Bearer test"}, plan,
            )
        self.assertEqual(
            [call[0] for call in submit.calls],
            ["POST", "POST", "PATCH", "GET", "GET", "GET"],
        )


    async def test_prepared_publisher_rejects_missing_truncated_flag(self):
        from github_atomic_publish import prepare_github_publish, publish_prepared_github_plan

        base_sha = "a" * 40
        tree_sha = "c" * 40
        commit_sha = "d" * 40
        prepare = FakeSession([
            FakeResponse(200, {"object": {"sha": base_sha}}),
            FakeResponse(200, {"tree": {"sha": "b" * 40}}),
        ])
        plan = await prepare_github_publish(
            prepare, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "main", "generated/order_60",
            {"main.py": "print('missing flag')"}, "publish",
        )
        submit = FakeSession([
            FakeResponse(201, {"sha": tree_sha}),
            FakeResponse(201, {"sha": commit_sha}),
            FakeResponse(200, {"ref": "refs/heads/main"}),
            FakeResponse(200, {"object": {"sha": commit_sha}}),
            FakeResponse(200, {
                "parents": [{"sha": base_sha}],
                "tree": {"sha": tree_sha},
            }),
            FakeResponse(200, {"tree": []}),
        ])
        with self.assertRaisesRegex(RuntimeError, "read-back was incomplete"):
            await publish_prepared_github_plan(
                submit, "https://api.github.com",
                {"Authorization": "Bearer test"}, plan,
            )


    async def test_prepared_publisher_rejects_malformed_recursive_tree_entry(self):
        from github_atomic_publish import prepare_github_publish, publish_prepared_github_plan

        base_sha = "a" * 40
        tree_sha = "c" * 40
        commit_sha = "d" * 40
        prepare = FakeSession([
            FakeResponse(200, {"object": {"sha": base_sha}}),
            FakeResponse(200, {"tree": {"sha": "b" * 40}}),
        ])
        plan = await prepare_github_publish(
            prepare, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "main", "generated/order_61",
            {"main.py": "print('malformed entry')"}, "publish",
        )
        submit = FakeSession([
            FakeResponse(201, {"sha": tree_sha}),
            FakeResponse(201, {"sha": commit_sha}),
            FakeResponse(200, {"ref": "refs/heads/main"}),
            FakeResponse(200, {"object": {"sha": commit_sha}}),
            FakeResponse(200, {
                "parents": [{"sha": base_sha}],
                "tree": {"sha": tree_sha},
            }),
            FakeResponse(200, {"truncated": False, "tree": [{"path": "main.py"}]}),
        ])
        with self.assertRaisesRegex(RuntimeError, "malformed entry"):
            await publish_prepared_github_plan(
                submit, "https://api.github.com",
                {"Authorization": "Bearer test"}, plan,
            )


    async def test_prepared_publisher_rejects_duplicate_recursive_tree_paths(self):
        from github_atomic_publish import prepare_github_publish, publish_prepared_github_plan

        base_sha = "a" * 40
        tree_sha = "c" * 40
        commit_sha = "d" * 40
        prepare = FakeSession([
            FakeResponse(200, {"object": {"sha": base_sha}}),
            FakeResponse(200, {"tree": {"sha": "b" * 40}}),
        ])
        plan = await prepare_github_publish(
            prepare, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "main", "generated/order_62",
            {"main.py": "print('duplicate path')"}, "publish",
        )
        entry = {
            "path": "generated/order_62/main.py",
            "mode": "100644",
            "type": "blob",
            "sha": "0" * 40,
        }
        submit = FakeSession([
            FakeResponse(201, {"sha": tree_sha}),
            FakeResponse(201, {"sha": commit_sha}),
            FakeResponse(200, {"ref": "refs/heads/main"}),
            FakeResponse(200, {"object": {"sha": commit_sha}}),
            FakeResponse(200, {
                "parents": [{"sha": base_sha}],
                "tree": {"sha": tree_sha},
            }),
            FakeResponse(200, {
                "truncated": False,
                "tree": [entry, dict(entry)],
            }),
        ])
        with self.assertRaisesRegex(RuntimeError, "duplicate path"):
            await publish_prepared_github_plan(
                submit, "https://api.github.com",
                {"Authorization": "Bearer test"}, plan,
            )


    async def test_prepared_publisher_rejects_malformed_commit_tree_metadata(self):
        from github_atomic_publish import prepare_github_publish, publish_prepared_github_plan

        base_sha = "a" * 40
        tree_sha = "c" * 40
        commit_sha = "d" * 40
        prepare = FakeSession([
            FakeResponse(200, {"object": {"sha": base_sha}}),
            FakeResponse(200, {"tree": {"sha": "b" * 40}}),
        ])
        plan = await prepare_github_publish(
            prepare, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "main", "generated/order_63",
            {"main.py": "print('malformed commit tree')"}, "publish",
        )
        submit = FakeSession([
            FakeResponse(201, {"sha": tree_sha}),
            FakeResponse(201, {"sha": commit_sha}),
            FakeResponse(200, {"ref": "refs/heads/main"}),
            FakeResponse(200, {"object": {"sha": commit_sha}}),
            FakeResponse(200, {
                "parents": [{"sha": base_sha}],
                "tree": [],
            }),
        ])
        with self.assertRaisesRegex(RuntimeError, "captured parent and tree"):
            await publish_prepared_github_plan(
                submit, "https://api.github.com",
                {"Authorization": "Bearer test"}, plan,
            )
        self.assertEqual(
            [call[0] for call in submit.calls],
            ["POST", "POST", "PATCH", "GET", "GET"],
        )


    async def test_prepared_publisher_rejects_non_object_recursive_tree_response(self):
        from github_atomic_publish import prepare_github_publish, publish_prepared_github_plan

        base_sha = "a" * 40
        tree_sha = "c" * 40
        commit_sha = "d" * 40
        prepare = FakeSession([
            FakeResponse(200, {"object": {"sha": base_sha}}),
            FakeResponse(200, {"tree": {"sha": "b" * 40}}),
        ])
        plan = await prepare_github_publish(
            prepare, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "main", "generated/order_64",
            {"main.py": "print('non-object tree response')"}, "publish",
        )
        submit = FakeSession([
            FakeResponse(201, {"sha": tree_sha}),
            FakeResponse(201, {"sha": commit_sha}),
            FakeResponse(200, {"ref": "refs/heads/main"}),
            FakeResponse(200, {"object": {"sha": commit_sha}}),
            FakeResponse(200, {
                "parents": [{"sha": base_sha}],
                "tree": {"sha": tree_sha},
            }),
            FakeResponse(200, ["not", "an", "object"]),
        ])
        with self.assertRaisesRegex(RuntimeError, "read-back was incomplete"):
            await publish_prepared_github_plan(
                submit, "https://api.github.com",
                {"Authorization": "Bearer test"}, plan,
            )


    async def test_prepared_publisher_rejects_invalid_tree_entry_metadata_values(self):
        from github_atomic_publish import prepare_github_publish, publish_prepared_github_plan

        base_sha = "a" * 40
        tree_sha = "c" * 40
        commit_sha = "d" * 40
        prepare = FakeSession([
            FakeResponse(200, {"object": {"sha": base_sha}}),
            FakeResponse(200, {"tree": {"sha": "b" * 40}}),
        ])
        plan = await prepare_github_publish(
            prepare, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "main", "generated/order_65",
            {"main.py": "print('invalid tree metadata')"}, "publish",
        )
        invalid_entries = [
            {"path": "unrelated.txt", "mode": "100666", "type": "blob", "sha": "e" * 40},
            {"path": "unrelated.txt", "mode": "100644", "type": "tag", "sha": "e" * 40},
            {"path": "unrelated.txt", "mode": "100644", "type": "blob", "sha": "z" * 40},
            {"path": "unrelated.txt", "mode": [], "type": "blob", "sha": "e" * 40},
            {"path": "unrelated.txt", "mode": "100644", "type": [], "sha": "e" * 40},
        ]
        for invalid_entry in invalid_entries:
            with self.subTest(entry=invalid_entry):
                submit = FakeSession([
                    FakeResponse(201, {"sha": tree_sha}),
                    FakeResponse(201, {"sha": commit_sha}),
                    FakeResponse(200, {"ref": "refs/heads/main"}),
                    FakeResponse(200, {"object": {"sha": commit_sha}}),
                    FakeResponse(200, {
                        "parents": [{"sha": base_sha}],
                        "tree": {"sha": tree_sha},
                    }),
                    FakeResponse(200, {"truncated": False, "tree": [invalid_entry]}),
                ])
                with self.assertRaisesRegex(RuntimeError, "malformed entry"):
                    await publish_prepared_github_plan(
                        submit, "https://api.github.com",
                        {"Authorization": "Bearer test"}, plan,
                    )


    async def test_prepared_publisher_rejects_unplanned_file_inside_project_root(self):
        import hashlib
        from github_atomic_publish import prepare_github_publish, publish_prepared_github_plan

        base_sha = "a" * 40
        tree_sha = "c" * 40
        commit_sha = "d" * 40
        content = "print('exact')"
        prepare = FakeSession([
            FakeResponse(200, {"object": {"sha": base_sha}}),
            FakeResponse(200, {"tree": {"sha": "b" * 40}}),
        ])
        plan = await prepare_github_publish(
            prepare, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "main", "generated/order_66",
            {"main.py": content}, "publish",
        )
        raw = content.encode("utf-8")
        expected_blob = hashlib.sha1(
            b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw
        ).hexdigest()
        submit = FakeSession([
            FakeResponse(201, {"sha": tree_sha}),
            FakeResponse(201, {"sha": commit_sha}),
            FakeResponse(200, {"ref": "refs/heads/main"}),
            FakeResponse(200, {"object": {"sha": commit_sha}}),
            FakeResponse(200, {
                "parents": [{"sha": base_sha}],
                "tree": {"sha": tree_sha},
            }),
            FakeResponse(200, {
                "truncated": False,
                "tree": [
                    {"path": "generated/order_66", "mode": "040000", "type": "tree", "sha": "f" * 40},
                    {"path": "generated/order_66/main.py", "mode": "100644", "type": "blob", "sha": expected_blob},
                    {"path": "generated/order_66/unplanned.txt", "mode": "100644", "type": "blob", "sha": "e" * 40},
                ],
            }),
        ])
        with self.assertRaisesRegex(RuntimeError, "unexpected path inside the generated project"):
            await publish_prepared_github_plan(
                submit, "https://api.github.com",
                {"Authorization": "Bearer test"}, plan,
            )


if __name__ == "__main__":
    unittest.main()
