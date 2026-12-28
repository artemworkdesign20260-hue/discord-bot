"""Regression tests for durable GitHub publication checkpoints."""

import ast
from pathlib import Path
import unittest


class GitHubPublicationCheckpointTests(unittest.TestCase):
    def test_publication_identity_is_saved_before_github_write(self):
        source = Path(__file__).resolve().parents[1] / "main.py"
        text = source.read_text(encoding="utf-8")
        ast.parse(text)

        function_start = text.index("async def build_and_deploy_software_bot(")
        function_end = text.find("\nasync def ", function_start + 1)
        function = text[function_start:function_end if function_end >= 0 else None]

        intent_path = function.index("order.project_repo_path = root_dir")
        intent_branch = function.index("order.project_branch = project_branch")
        intent_commit = function.index("order.project_commit_sha = None")
        intent_save = function.index("await save_order(order)", intent_path)
        publish = function.index("publish_result = await publish_files_atomically")

        self.assertLess(intent_path, intent_save)
        self.assertLess(intent_branch, intent_save)
        self.assertLess(intent_commit, intent_save)
        self.assertLess(intent_save, publish)

    def test_commit_sha_is_saved_before_success_notification(self):
        source = Path(__file__).resolve().parents[1] / "main.py"
        text = source.read_text(encoding="utf-8")
        ast.parse(text)

        function_start = text.index("async def build_and_deploy_software_bot(")
        function_end = text.find("\nasync def ", function_start + 1)
        function = text[function_start:function_end if function_end >= 0 else None]

        publish = function.index("publish_result = await publish_files_atomically")
        commit_assignment = function.index(
            'order.project_commit_sha = publish_result["commit"]', publish
        )
        commit_save = function.index("await save_order(order)", commit_assignment)
        success_notice = function.index(
            "опубліковано одним комітом.", commit_save
        )

        self.assertLess(publish, commit_assignment)
        self.assertLess(commit_assignment, commit_save)
        self.assertLess(commit_save, success_notice)


if __name__ == "__main__":
    unittest.main()
