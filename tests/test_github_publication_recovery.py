import ast
from pathlib import Path
import unittest


SOURCE_PATH = Path(__file__).resolve().parents[1] / "main.py"


def load_function_source(name):
    source = SOURCE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name
    )
    return source, function, ast.get_source_segment(source, function)


class GitHubPublicationRecoveryTests(unittest.TestCase):
    def test_github_recovery_runs_before_generic_render_quarantine(self):
        _, _, source = load_function_source("recover_unlinked_render_services")

        verify_index = source.index("verify_uncertain_github_publications()")
        quarantine_index = source.index(
            "mark_invalid_interrupted_render_orders_for_manual_review()"
        )
        self.assertLess(verify_index, quarantine_index)

    def test_recovery_worker_only_verifies_and_never_deploys_or_republishes(self):
        _, _, source = load_function_source("verify_uncertain_github_publications")

        self.assertIn("verify_branch_commit_read_only(", source)
        self.assertNotIn("publish_files_atomically", source)
        self.assertNotIn("create_service", source)
        self.assertNotIn("render_deploy", source)
        self.assertNotIn("release_generated_discord_token", source)
        self.assertIn("'github_publication_verified'", source)
        self.assertIn("'github_publication_token_required'", source)

    def test_github_retry_is_preserved_when_render_credentials_are_missing(self):
        _, _, source = load_function_source("recover_unlinked_render_services")

        credentials_guard = source.index("if not RENDER_API_KEY or not GITHUB_REPO:")
        return_statement = source.index("return github_verification_retry", credentials_guard)
        self.assertLess(credentials_guard, return_statement)

    def test_worker_claims_only_uncertain_orders_with_exact_commit_checkpoint(self):
        _, function, _ = load_function_source("verify_uncertain_github_publications")
        sql_literals = [
            node.value for node in ast.walk(function)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and "WITH candidate AS" in node.value
        ]
        self.assertTrue(sql_literals)
        query = sql_literals[0]
        self.assertIn("status IN ('INTERRUPTED', 'ERROR')", query)
        self.assertIn("error_stage' = 'github_publish'", query)
        self.assertIn("project_commit_sha", query)
        self.assertIn("~ '^[a-f0-9]{40}$'", query)
        self.assertIn("FOR UPDATE SKIP LOCKED", query)
        self.assertIn("github_publication_verify_claim_until_epoch", query)

    def test_result_write_is_guarded_by_claim_and_expected_sha(self):
        _, _, source = load_function_source("verify_uncertain_github_publications")

        self.assertIn("payload->>'github_publication_verify_claim_until_epoch' = $2", source)
        self.assertIn("payload->>'project_commit_sha' = $3", source)
        self.assertIn("'github_branch_missing_or_sha_mismatch'", source)
        self.assertIn("'invalid_persisted_github_checkpoint'", source)

    def test_render_quarantine_excludes_well_formed_github_publication_checkpoint(self):
        _, function, _ = load_function_source(
            "mark_invalid_interrupted_render_orders_for_manual_review"
        )
        sql_literals = [
            node.value for node in ast.walk(function)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and "github_publish" in node.value
        ]
        self.assertTrue(sql_literals)
        query = sql_literals[0]
        self.assertIn("project_repo_path", query)
        self.assertIn("project_branch", query)
        self.assertIn("project_commit_sha", query)
        self.assertIn("AND NOT", query)


if __name__ == "__main__":
    unittest.main()
