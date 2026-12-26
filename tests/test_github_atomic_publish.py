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
    def test_git_blob_sha_matches_known_git_object_hash(self):
        from github_atomic_publish import git_blob_sha
        self.assertEqual(
            git_blob_sha("hello\n"),
            "ce013625030ba8dba906f756967f9e9ca394464a",
        )

    async def test_manifest_recovery_fetches_exact_published_file_contents(self):
        import base64
        from github_atomic_publish import (
            build_github_file_manifest,
            fetch_published_project_files,
        )

        files = {"main.py": "print('resume')\\n", "requirements.txt": "discord.py"}
        root = "generated_projects/order_41_ab12cd"
        manifest = build_github_file_manifest(root, files)
        blob_responses = []
        for filename, content in sorted(files.items()):
            raw = content.encode("utf-8")
            blob_responses.append(FakeResponse(200, {
                "encoding": "base64",
                "content": base64.b64encode(raw).decode("ascii"),
            }))
        tree = [
            {"path": path, "type": "blob", "sha": sha}
            for path, sha in manifest.items()
        ]
        session = FakeSession([
            FakeResponse(200, {"object": {"sha": "a" * 40}}),
            FakeResponse(200, {
                "sha": "a" * 40,
                "message": "Grox: publish complete project for order #41",
                "tree": {"sha": "b" * 40},
            }),
            FakeResponse(200, {"truncated": False, "tree": tree}),
            *blob_responses,
        ])

        recovered = await fetch_published_project_files(
            session,
            "https://api.github.com",
            {"Authorization": "Bearer test"},
            "owner/repo",
            "generated-projects/order_41_ab12cd",
            root,
            manifest,
            "Grox: publish complete project for order #41",
            expected_commit_sha="a" * 40,
        )

        self.assertEqual(recovered["files"], files)
        self.assertEqual(recovered["commit"], "a" * 40)
        self.assertEqual(recovered["tree"], "b" * 40)

    async def test_immutable_commit_recovery_survives_branch_advancement(self):
        import base64
        from github_atomic_publish import (
            build_github_file_manifest,
            fetch_published_project_files_at_commit,
        )

        files = {"src/main.py": "print('original')\\n", "requirements.txt": "discord.py\\n"}
        root = "generated_projects/order_41_ab12cd"
        manifest = build_github_file_manifest(root, files)
        blob_responses = [
            FakeResponse(200, {
                "encoding": "base64",
                "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
            })
            for _, content in sorted(files.items())
        ]
        tree = [
            {"path": f"{root}/src", "type": "tree", "mode": "040000", "sha": "c" * 40},
            *[
                {"path": path, "type": "blob", "mode": "100644", "sha": sha}
                for path, sha in manifest.items()
            ],
        ]
        session = FakeSession([
            FakeResponse(200, {
                "sha": "a" * 40,
                "message": "Grox: publish complete project for order #41",
                "tree": {"sha": "b" * 40},
            }),
            FakeResponse(200, {"truncated": False, "tree": tree}),
            *blob_responses,
        ])
        recovered = await fetch_published_project_files_at_commit(
            session,
            "https://api.github.com",
            {"Authorization": "Bearer test"},
            "owner/repo",
            root,
            manifest,
            "a" * 40,
            "Grox: publish complete project for order #41",
        )
        self.assertEqual(recovered["files"], files)
        self.assertEqual(recovered["commit"], "a" * 40)
        self.assertEqual(len(session.calls), 4)

    async def test_immutable_commit_recovery_rejects_unexpected_leaf_modes_and_types(self):
        from github_atomic_publish import (
            build_github_file_manifest,
            fetch_published_project_files_at_commit,
        )

        files = {"main.py": "print('original')\\n"}
        root = "generated_projects/order_41_ab12cd"
        manifest = build_github_file_manifest(root, files)
        cases = (
            [{"path": f"{root}/main.py", "type": "blob", "mode": "100755", "sha": next(iter(manifest.values()))}],
            [
                {"path": f"{root}/main.py", "type": "blob", "mode": "100644", "sha": next(iter(manifest.values()))},
                {"path": f"{root}/vendor", "type": "commit", "mode": "160000", "sha": "c" * 40},
            ],
        )
        for tree in cases:
            session = FakeSession([
                FakeResponse(200, {
                    "sha": "a" * 40,
                    "message": "Grox: publish complete project for order #41",
                    "tree": {"sha": "b" * 40},
                }),
                FakeResponse(200, {"truncated": False, "tree": tree}),
            ])
            with self.subTest(tree=tree):
                recovered = await fetch_published_project_files_at_commit(
                    session,
                    "https://api.github.com",
                    {"Authorization": "Bearer test"},
                    "owner/repo",
                    root,
                    manifest,
                    "a" * 40,
                    "Grox: publish complete project for order #41",
                )
                self.assertIsNone(recovered)
                self.assertEqual(len(session.calls), 2)

    async def test_immutable_commit_recovery_rejects_unsafe_manifest_paths_before_io(self):
        from github_atomic_publish import fetch_published_project_files_at_commit

        root = "generated_projects/order_41_ab12cd"
        invalid_manifests = (
            {f"{root}/sub\\\\main.py": "a" * 40},
            {f"{root}/../outside.py": "a" * 40},
        )
        for manifest in invalid_manifests:
            session = FakeSession([])
            with self.subTest(manifest=manifest), self.assertRaises(ValueError):
                await fetch_published_project_files_at_commit(
                    session,
                    "https://api.github.com",
                    {"Authorization": "Bearer test"},
                    "owner/repo",
                    root,
                    manifest,
                    "a" * 40,
                    "Grox: publish complete project for order #41",
                )
            self.assertEqual(session.calls, [])

    async def test_manifest_recovery_rejects_a_different_commit_sha(self):
        from github_atomic_publish import fetch_published_project_files

        session = FakeSession([
            FakeResponse(200, {"object": {"sha": "a" * 40}}),
        ])
        recovered = await fetch_published_project_files(
            session,
            "https://api.github.com",
            {"Authorization": "Bearer test"},
            "owner/repo",
            "generated-projects/order_41_ab12cd",
            "generated_projects/order_41_ab12cd",
            {"generated_projects/order_41_ab12cd/main.py": "c" * 40},
            "Grox: publish complete project for order #41",
            expected_commit_sha="b" * 40,
        )
        self.assertIsNone(recovered)
        self.assertEqual(len(session.calls), 1)

    async def test_reconciles_exact_branch_commit_and_file_blob_contents(self):
        import hashlib
        from github_atomic_publish import reconcile_published_project

        files = {"main.py": "print('ok')", "requirements.txt": "discord.py\n"}
        root = "generated/order_41_ab12cd"
        entries = []
        for filename, content in files.items():
            path = f"{root}/{filename}"
            raw = content.encode("utf-8")
            blob = b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw
            entries.append({
                "path": path,
                "type": "blob",
                "sha": hashlib.sha1(blob).hexdigest(),
            })
        session = FakeSession([
            FakeResponse(200, {"object": {"sha": "a" * 40}}),
            FakeResponse(200, {
                "message": "Grox: publish complete project for order #41",
                "tree": {"sha": "b" * 40},
            }),
            FakeResponse(200, {"truncated": False, "tree": entries}),
        ])

        result = await reconcile_published_project(
            session,
            "https://api.github.com",
            {"Authorization": "Bearer test"},
            "owner/repo",
            "generated-projects/order_41_ab12cd",
            root,
            files,
            "Grox: publish complete project for order #41",
        )

        self.assertEqual(result["commit"], "a" * 40)
        self.assertEqual(result["tree"], "b" * 40)
        self.assertEqual(result["files"], 2)
        self.assertTrue(result["reconciled"])
        self.assertEqual([call[0] for call in session.calls], ["GET", "GET", "GET"])

    async def test_reconciliation_returns_none_for_missing_branch(self):
        from github_atomic_publish import reconcile_published_project

        session = FakeSession([FakeResponse(404, {"message": "Not Found"})])
        result = await reconcile_published_project(
            session,
            "https://api.github.com",
            {"Authorization": "Bearer test"},
            "owner/repo",
            "generated-projects/order_41_ab12cd",
            "generated/order_41_ab12cd",
            {"main.py": "print('ok')"},
            "Grox: publish complete project for order #41",
        )
        self.assertIsNone(result)
        self.assertEqual(len(session.calls), 1)

    async def test_reconciliation_rejects_mismatched_blob_content(self):
        from github_atomic_publish import reconcile_published_project

        session = FakeSession([
            FakeResponse(200, {"object": {"sha": "a" * 40}}),
            FakeResponse(200, {
                "message": "Grox: publish complete project for order #41",
                "tree": {"sha": "b" * 40},
            }),
            FakeResponse(200, {
                "truncated": False,
                "tree": [{
                    "path": "generated/order_41_ab12cd/main.py",
                    "type": "blob",
                    "sha": "f" * 40,
                }],
            }),
        ])
        result = await reconcile_published_project(
            session,
            "https://api.github.com",
            {"Authorization": "Bearer test"},
            "owner/repo",
            "generated-projects/order_41_ab12cd",
            "generated/order_41_ab12cd",
            {"main.py": "print('ok')"},
            "Grox: publish complete project for order #41",
        )
        self.assertIsNone(result)

    async def test_reconciliation_fails_closed_on_truncated_git_tree(self):
        from github_atomic_publish import reconcile_published_project

        session = FakeSession([
            FakeResponse(200, {"object": {"sha": "a" * 40}}),
            FakeResponse(200, {
                "message": "Grox: publish complete project for order #41",
                "tree": {"sha": "b" * 40},
            }),
            FakeResponse(200, {"truncated": True, "tree": []}),
        ])
        with self.assertRaisesRegex(RuntimeError, "truncated"):
            await reconcile_published_project(
                session,
                "https://api.github.com",
                {"Authorization": "Bearer test"},
                "owner/repo",
                "generated-projects/order_41_ab12cd",
                "generated/order_41_ab12cd",
                {"main.py": "print('ok')"},
                "Grox: publish complete project for order #41",
            )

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
            session.calls[-2][2]["json"],
            {
                "ref": "refs/heads/generated-projects/order_1_ab12cd",
                "sha": "commit-new",
            },
        )

    async def test_rejects_branch_advanced_after_successful_update(self):
        from github_atomic_publish import publish_files_atomically

        session = FakeSession([
            FakeResponse(200, {"object": {"sha": "base123"}}),
            FakeResponse(200, {"tree": {"sha": "treebase"}}),
            FakeResponse(201, {"sha": "tree-new"}),
            FakeResponse(201, {"sha": "commit-new"}),
            FakeResponse(200, {"ref": "refs/heads/main"}),
            FakeResponse(200, {"object": {"sha": "unexpected-descendant"}}),
        ])
        with self.assertRaisesRegex(RuntimeError, "branch head moved"):
            await publish_files_atomically(
                session, "https://api.github.com", {"Authorization": "Bearer test"},
                "owner/repo", "main", "generated/order_race",
                {"main.py": "print('ok')"}, "publish complete project",
            )

        self.assertEqual(
            [call[0] for call in session.calls],
            ["GET", "GET", "POST", "POST", "PATCH", "GET"],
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


    async def test_reconciles_exact_repair_overlay_and_preserves_every_other_path(self):
        import hashlib
        from github_atomic_publish import reconcile_published_project_overlay

        root = "generated_projects/order_41_ab12cd"
        files = {"main.py": "print('fixed')\n", "requirements.txt": "discord.py\n"}
        source_sha = "a" * 40
        child_sha = "b" * 40
        source_tree_sha = "c" * 40
        child_tree_sha = "d" * 40

        def blob(path, content):
            raw = content.encode("utf-8")
            return {
                "path": path,
                "type": "blob",
                "mode": "100644",
                "sha": hashlib.sha1(
                    b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw
                ).hexdigest(),
            }

        old_files = {
            f"{root}/main.py": "print('old')\n",
            f"{root}/requirements.txt": "discord.py\n",
            f"{root}/README.md": "# generated\n",
        }
        new_files = {**old_files, f"{root}/main.py": files["main.py"]}
        parent_tree_entries = [blob(path, content) for path, content in old_files.items()]
        child_tree_entries = [blob(path, content) for path, content in new_files.items()]
        session = FakeSession([
            FakeResponse(200, {"object": {"sha": child_sha}}),
            FakeResponse(200, {
                "message": "Grox: repair project for order #41 attempt 1",
                "parents": [{"sha": source_sha}],
                "tree": {"sha": child_tree_sha},
            }),
            FakeResponse(200, {"tree": {"sha": source_tree_sha}}),
            FakeResponse(200, {"truncated": False, "tree": child_tree_entries}),
            FakeResponse(200, {"truncated": False, "tree": parent_tree_entries}),
        ])

        result = await reconcile_published_project_overlay(
            session, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "generated-projects/order_41_ab12cd", root, files,
            "Grox: repair project for order #41 attempt 1", source_sha,
        )

        self.assertEqual(result["commit"], child_sha)
        self.assertEqual(result["parent"], source_sha)
        self.assertEqual(result["changed_files"], 1)
        self.assertTrue(result["reconciled"])
        self.assertEqual([call[0] for call in session.calls], ["GET"] * 5)

    async def test_reconciles_complete_project_with_regenerated_readme(self):
        import hashlib
        from github_atomic_publish import reconcile_published_project_overlay

        root = "generated_projects/order_41_ab12cd"
        source_sha = "a" * 40
        child_sha = "b" * 40
        files = {
            "main.py": "print('fixed')\n",
            "requirements.txt": "discord.py\naiohttp\n",
            "README.md": "# Updated dependencies\n",
        }

        def blob(path, content):
            raw = content.encode("utf-8")
            return {
                "path": path,
                "type": "blob",
                "mode": "100644",
                "sha": hashlib.sha1(
                    b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw
                ).hexdigest(),
            }

        parent_files = {
            f"{root}/main.py": "print('broken')\n",
            f"{root}/requirements.txt": "discord.py\n",
            f"{root}/README.md": "# Old dependencies\n",
            f"{root}/.gitignore": ".env\n",
        }
        child_files = {**parent_files, **{
            f"{root}/{name}": content for name, content in files.items()
        }}
        session = FakeSession([
            FakeResponse(200, {"object": {"sha": child_sha}}),
            FakeResponse(200, {
                "message": "Grox: repair project for order #41 attempt 1",
                "parents": [{"sha": source_sha}],
                "tree": {"sha": "d" * 40},
            }),
            FakeResponse(200, {"tree": {"sha": "c" * 40}}),
            FakeResponse(200, {"truncated": False, "tree": [
                blob(path, content) for path, content in child_files.items()
            ]}),
            FakeResponse(200, {"truncated": False, "tree": [
                blob(path, content) for path, content in parent_files.items()
            ]}),
        ])

        result = await reconcile_published_project_overlay(
            session, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "generated-projects/order_41_ab12cd", root, files,
            "Grox: repair project for order #41 attempt 1", source_sha,
        )

        self.assertEqual(result["commit"], child_sha)
        self.assertEqual(result["files"], 3)
        self.assertEqual(result["changed_files"], 3)
        self.assertTrue(result["reconciled"])

    async def test_repair_overlay_rejects_changes_outside_the_allowed_file_pair(self):
        import hashlib
        from github_atomic_publish import reconcile_published_project_overlay

        root = "generated_projects/order_41_ab12cd"
        files = {"main.py": "print('fixed')\n", "requirements.txt": "discord.py\n"}
        source_sha = "a" * 40

        def blob(path, content):
            raw = content.encode("utf-8")
            return {
                "path": path, "type": "blob", "mode": "100644",
                "sha": hashlib.sha1(
                    b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw
                ).hexdigest(),
            }

        parent_tree = [
            blob(f"{root}/main.py", "print('old')\n"),
            blob(f"{root}/requirements.txt", "discord.py\n"),
            blob(f"{root}/README.md", "# old\n"),
        ]
        child_tree = [
            blob(f"{root}/main.py", files["main.py"]),
            blob(f"{root}/requirements.txt", files["requirements.txt"]),
            blob(f"{root}/README.md", "# tampered\n"),
        ]
        session = FakeSession([
            FakeResponse(200, {"object": {"sha": "b" * 40}}),
            FakeResponse(200, {
                "message": "Grox: repair project for order #41 attempt 1",
                "parents": [{"sha": source_sha}],
                "tree": {"sha": "d" * 40},
            }),
            FakeResponse(200, {"tree": {"sha": "c" * 40}}),
            FakeResponse(200, {"truncated": False, "tree": child_tree}),
            FakeResponse(200, {"truncated": False, "tree": parent_tree}),
        ])

        result = await reconcile_published_project_overlay(
            session, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "generated-projects/order_41_ab12cd", root, files,
            "Grox: repair project for order #41 attempt 1", source_sha,
        )
        self.assertIsNone(result)

    async def test_repair_overlay_rejects_mode_or_submodule_changes_outside_allowed_pair(self):
        from github_atomic_publish import git_blob_sha, reconcile_published_project_overlay
        root = "generated_projects/order_41_ab12cd"
        source_sha = "a" * 40
        child_sha = "b" * 40
        files = {"main.py": "print('fixed')\n", "requirements.txt": "discord.py\n"}
        expected_main = git_blob_sha(files["main.py"])
        expected_requirements = git_blob_sha(files["requirements.txt"])
        unchanged_readme = git_blob_sha("# readme\n")
        cases = (
            (
                {"path": f"{root}/README.md", "type": "blob", "mode": "100644", "sha": unchanged_readme},
                {"path": f"{root}/README.md", "type": "blob", "mode": "100755", "sha": unchanged_readme},
            ),
            (
                {"path": f"{root}/vendor", "type": "blob", "mode": "100644", "sha": "c" * 40},
                {"path": f"{root}/vendor", "type": "commit", "mode": "160000", "sha": "d" * 40},
            ),
        )
        for parent_leaf, child_leaf in cases:
            with self.subTest(parent=parent_leaf, child=child_leaf):
                parent_entries = [
                    {"path": f"{root}/main.py", "type": "blob", "mode": "100644", "sha": "e" * 40},
                    {"path": f"{root}/requirements.txt", "type": "blob", "mode": "100644", "sha": expected_requirements},
                    parent_leaf,
                ]
                child_entries = [
                    {"path": f"{root}/main.py", "type": "blob", "mode": "100644", "sha": expected_main},
                    {"path": f"{root}/requirements.txt", "type": "blob", "mode": "100644", "sha": expected_requirements},
                    child_leaf,
                ]
                session = FakeSession([
                    FakeResponse(200, {"object": {"sha": child_sha}}),
                    FakeResponse(200, {
                        "message": "Grox: repair project for order #41 attempt 1",
                        "parents": [{"sha": source_sha}],
                        "tree": {"sha": "f" * 40},
                    }),
                    FakeResponse(200, {"tree": {"sha": "1" * 40}}),
                    FakeResponse(200, {"truncated": False, "tree": child_entries}),
                    FakeResponse(200, {"truncated": False, "tree": parent_entries}),
                ])
                result = await reconcile_published_project_overlay(
                    session, "https://api.github.com", {"Authorization": "Bearer test"},
                    "owner/repo", "generated-projects/order_41_ab12cd", root, files,
                    "Grox: repair project for order #41 attempt 1", source_sha,
                )
                self.assertIsNone(result)

    async def test_repair_overlay_rejects_wrong_parent_without_fetching_trees(self):
        from github_atomic_publish import reconcile_published_project_overlay

        session = FakeSession([
            FakeResponse(200, {"object": {"sha": "b" * 40}}),
            FakeResponse(200, {
                "message": "Grox: repair project for order #41 attempt 1",
                "parents": [{"sha": "e" * 40}],
                "tree": {"sha": "d" * 40},
            }),
        ])
        result = await reconcile_published_project_overlay(
            session, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "generated-projects/order_41_ab12cd",
            "generated_projects/order_41_ab12cd",
            {"main.py": "print('fixed')\n", "requirements.txt": "discord.py\n"},
            "Grox: repair project for order #41 attempt 1", "a" * 40,
        )
        self.assertIsNone(result)
        self.assertEqual(len(session.calls), 2)

    async def test_publish_repair_requires_branch_to_remain_at_verified_source(self):
        from github_atomic_publish import publish_files_atomically

        session = FakeSession([
            FakeResponse(200, {"object": {"sha": "b" * 40}}),
        ])
        with self.assertRaisesRegex(RuntimeError, "moved"):
            await publish_files_atomically(
                session, "https://api.github.com", {"Authorization": "Bearer test"},
                "owner/repo", "generated-projects/order_41_ab12cd",
                "generated_projects/order_41_ab12cd",
                {"main.py": "print('fixed')", "requirements.txt": "discord.py"},
                "Grox: repair project for order #41 attempt 1",
                expected_base_commit_sha="a" * 40,
            )
        self.assertEqual(len(session.calls), 1)


    async def test_immutable_repair_commit_reconciles_complete_project_after_branch_advancement(self):
        from github_atomic_publish import (
            git_blob_sha,
            reconcile_published_project_overlay_at_commit,
        )

        source_sha = "a" * 40
        repair_sha = "b" * 40
        main_source = "print('broken')\n"
        main_fixed = "print('fixed')\n"
        requirements = "discord.py\n"
        readme_source = "# Existing project\n"
        readme_updated = "# Updated dependencies\n"
        source_main_sha = git_blob_sha(main_source)
        fixed_main_sha = git_blob_sha(main_fixed)
        requirements_sha = git_blob_sha(requirements)
        source_readme_sha = git_blob_sha(readme_source)
        updated_readme_sha = git_blob_sha(readme_updated)
        root = "generated_projects/order_41_ab12cd"
        complete_files = {
            "main.py": main_fixed,
            "requirements.txt": requirements,
            "README.md": readme_updated,
        }
        session = FakeSession([
            FakeResponse(200, {
                "sha": repair_sha,
                "message": "Grox: repair project for order #41 attempt 1",
                "parents": [{"sha": source_sha}],
                "tree": {"sha": "c" * 40},
            }),
            FakeResponse(200, {
                "sha": source_sha,
                "tree": {"sha": "d" * 40},
            }),
            FakeResponse(200, {
                "truncated": False,
                "tree": [
                    {"path": root + "/main.py", "type": "blob", "mode": "100644", "sha": fixed_main_sha},
                    {"path": root + "/requirements.txt", "type": "blob", "mode": "100644", "sha": requirements_sha},
                    {"path": root + "/README.md", "type": "blob", "mode": "100644", "sha": updated_readme_sha},
                ],
            }),
            FakeResponse(200, {
                "truncated": False,
                "tree": [
                    {"path": root + "/main.py", "type": "blob", "mode": "100644", "sha": source_main_sha},
                    {"path": root + "/requirements.txt", "type": "blob", "mode": "100644", "sha": requirements_sha},
                    {"path": root + "/README.md", "type": "blob", "mode": "100644", "sha": source_readme_sha},
                ],
            }),
        ])

        result = await reconcile_published_project_overlay_at_commit(
            session,
            "https://api.github.com",
            {"Authorization": "Bearer test"},
            "owner/repo",
            root,
            complete_files,
            "Grox: repair project for order #41 attempt 1",
            source_sha,
            repair_sha,
        )
        self.assertEqual(result, {
            "commit": repair_sha,
            "tree": "c" * 40,
            "parent": source_sha,
            "files": 3,
            "changed_files": 2,
            "reconciled": True,
        })
        self.assertEqual(len(session.calls), 4)

    async def test_immutable_repair_reconciliation_rejects_unexpected_changed_file(self):
        from github_atomic_publish import (
            git_blob_sha,
            reconcile_published_project_overlay_at_commit,
        )

        source_sha = "a" * 40
        repair_sha = "b" * 40
        root = "generated_projects/order_41_ab12cd"
        fixed_main = "print('fixed')"
        requirements = "discord.py"
        readme_sha = git_blob_sha("# Original")
        changed_readme_sha = git_blob_sha("# Tampered")
        session = FakeSession([
            FakeResponse(200, {
                "sha": repair_sha,
                "message": "Grox: repair project for order #41 attempt 1",
                "parents": [{"sha": source_sha}],
                "tree": {"sha": "c" * 40},
            }),
            FakeResponse(200, {"sha": source_sha, "tree": {"sha": "d" * 40}}),
            FakeResponse(200, {
                "truncated": False,
                "tree": [
                    {"path": root + "/main.py", "type": "blob", "mode": "100644", "sha": git_blob_sha(fixed_main)},
                    {"path": root + "/requirements.txt", "type": "blob", "mode": "100644", "sha": git_blob_sha(requirements)},
                    {"path": root + "/README.md", "type": "blob", "mode": "100644", "sha": changed_readme_sha},
                ],
            }),
            FakeResponse(200, {
                "truncated": False,
                "tree": [
                    {"path": root + "/main.py", "type": "blob", "mode": "100644", "sha": git_blob_sha("print('broken')")},
                    {"path": root + "/requirements.txt", "type": "blob", "mode": "100644", "sha": git_blob_sha(requirements)},
                    {"path": root + "/README.md", "type": "blob", "mode": "100644", "sha": readme_sha},
                ],
            }),
        ])

        result = await reconcile_published_project_overlay_at_commit(
            session, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", root,
            {"main.py": fixed_main, "requirements.txt": requirements},
            "Grox: repair project for order #41 attempt 1", source_sha, repair_sha,
        )
        self.assertIsNone(result)

    async def test_immutable_repair_reconciliation_rejects_wrong_parent_before_tree_reads(self):
        from github_atomic_publish import reconcile_published_project_overlay_at_commit

        session = FakeSession([
            FakeResponse(200, {
                "sha": "b" * 40,
                "message": "Grox: repair project for order #41 attempt 1",
                "parents": [{"sha": "e" * 40}],
                "tree": {"sha": "c" * 40},
            }),
        ])
        result = await reconcile_published_project_overlay_at_commit(
            session, "https://api.github.com", {"Authorization": "Bearer test"},
            "owner/repo", "generated_projects/order_41_ab12cd",
            {"main.py": "print('fixed')", "requirements.txt": "discord.py"},
            "Grox: repair project for order #41 attempt 1", "a" * 40, "b" * 40,
        )
        self.assertIsNone(result)
        self.assertEqual(len(session.calls), 1)


if __name__ == "__main__":
    unittest.main()
