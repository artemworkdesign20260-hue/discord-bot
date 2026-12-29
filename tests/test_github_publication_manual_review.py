import ast
from pathlib import Path
import unittest


class GitHubPublicationManualReviewTests(unittest.TestCase):
    def test_uncertain_github_checkpoint_gets_specific_manual_review_reason(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "mark_invalid_interrupted_render_orders_for_manual_review"
        )
        queries = [
            node.value
            for node in ast.walk(function)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and "github_publication_requires_verification" in node.value
        ]

        self.assertTrue(queries)
        query = queries[0]
        self.assertIn("candidate.payload->>'error_stage' = 'github_publish'", query)
        self.assertIn("project_repo_path", query)
        self.assertIn("project_branch", query)

    def test_github_manual_review_reason_does_not_trigger_a_publication_retry(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "recover_unlinked_render_services"
        )
        source = ast.get_source_segment(source_path.read_text(encoding="utf-8"), function)

        self.assertNotIn("publish_files_atomically", source)
        self.assertNotIn("create_service", source)


if __name__ == "__main__":
    unittest.main()
