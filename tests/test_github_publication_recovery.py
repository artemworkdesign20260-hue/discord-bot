import ast
from pathlib import Path
import unittest


SOURCE_PATH = Path(__file__).resolve().parents[1] / "main.py"
SOURCE = SOURCE_PATH.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


def function_source(name, node_type=ast.AsyncFunctionDef):
    node = next(
        item for item in TREE.body
        if isinstance(item, node_type) and item.name == name
    )
    return ast.get_source_segment(SOURCE, node)


class GitHubPublicationRecoveryTests(unittest.TestCase):
    def test_worker_claims_only_uncertain_github_publication_orders(self):
        source = function_source("recover_uncertain_github_publications")
        self.assertIn("status IN ('INTERRUPTED', 'ERROR')", source)
        self.assertIn("payload->>'error_stage' = 'github_publish'", source)
        self.assertIn("project_repo_path", source)
        self.assertIn("project_branch", source)
        self.assertIn("project_commit_sha", source)
        self.assertIn("FOR UPDATE SKIP LOCKED", source)
        self.assertIn("github_publication_verification_claim_until_epoch", source)

    def test_claim_query_treats_malformed_and_oversized_lease_values_as_expired(self):
        source = function_source("recover_uncertain_github_publications")
        self.assertIn("translate(", source)
        self.assertIn("'0123456789'", source)
        self.assertIn("length(payload->>'github_publication_verification_claim_until_epoch') <= 18", source)
        self.assertIn("THEN (payload->>'github_publication_verification_claim_until_epoch')::numeric", source)
        self.assertIn("ELSE 0", source)
        self.assertNotIn("github_publication_verification_claim_until_epoch')::bigint", source)

    def test_verifier_uses_read_only_helper_and_never_republishes_or_deploys(self):
        source = function_source("recover_uncertain_github_publications")
        self.assertIn("verify_branch_commit_read_only(", source)
        self.assertNotIn("publish_files_atomically", source)
        self.assertNotIn("create_service(", source)
        self.assertNotIn("render_deploy", source)

    def test_exact_match_keeps_order_for_token_manual_review(self):
        source = function_source("recover_uncertain_github_publications")
        self.assertIn('status = "verified"', source)
        self.assertIn('"github_published_token_required"', source)
        self.assertIn("'github_publication_verified', $4::boolean", source)
        self.assertIn("'render_recovery_manual_review', TRUE", source)
        self.assertNotIn("SET status = 'COMPLETED'", source)

    def test_non_match_is_terminal_manual_review_not_an_automatic_retry(self):
        source = function_source("recover_uncertain_github_publications")
        self.assertIn('status = "not_matched"', source)
        self.assertIn('"github_branch_missing_or_sha_mismatch"', source)
        self.assertIn("'not_matched', 'invalid_checkpoint'", source)

    def test_transient_api_failure_releases_claim_and_requests_bounded_retry(self):
        source = function_source("recover_uncertain_github_publications")
        self.assertIn("await release_claim()", source)
        self.assertIn("return True", source)
        self.assertIn("lease will expire", source)

    def test_startup_verifies_github_before_render_quarantine(self):
        initialize = function_source("initialize_database")
        self.assertLess(
            initialize.index("await recover_uncertain_github_publications()"),
            initialize.index("await recover_unlinked_render_services()"),
        )

    def test_runtime_retry_loop_runs_github_verification_and_tracks_pending_work(self):
        source = function_source("run_recovered_order_verification_with_retries")
        self.assertIn("needs_github_retry = await recover_uncertain_github_publications()", source)
        self.assertIn("needs_github_retry", source)
        self.assertIn("or needs_sandbox_retry", source)

    def test_updates_are_guarded_by_claim_and_expected_identity(self):
        source = function_source("recover_uncertain_github_publications")
        self.assertIn("payload->>'github_publication_verification_claim_until_epoch' = $2", source)
        self.assertIn("payload->>'project_commit_sha' = $3", source)
        self.assertIn("payload->>'project_branch' = $7", source)
        self.assertIn("payload->>'project_repo_path' = $5", source)
        self.assertIn("payload->>'project_repo_path' = $8", source)

    def test_jsonb_recovery_status_and_reason_parameters_have_explicit_text_types(self):
        source = function_source("recover_uncertain_github_publications")
        self.assertIn("'github_publication_verification_status', $5::text", source)
        self.assertIn("'render_recovery_manual_review_reason', $6::text", source)

    def test_worker_keeps_bounded_loop_awake_for_remaining_checkpoints(self):
        source = function_source("recover_uncertain_github_publications")
        self.assertIn("pending = await connection.fetchval(", source)
        self.assertIn("return bool(pending)", source)

    def test_stale_order_save_preserves_github_recovery_metadata(self):
        source = function_source("save_order")
        for field in (
            "github_publication_verification_claim_until_epoch",
            "github_publication_verified",
            "github_publication_verification_status",
            "github_publication_verification_reason",
            "github_publication_verified_at",
        ):
            self.assertIn(field, source)


if __name__ == "__main__":
    unittest.main()
