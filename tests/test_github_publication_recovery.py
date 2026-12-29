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
        self.assertIn("'github_branch_ref_non_match'", source)
        self.assertIn("'invalid_persisted_github_checkpoint'", source)

    def test_save_order_preserves_database_owned_github_recovery_metadata(self):
        _, function, _ = load_function_source("save_order")
        sql_literals = [
            node.value for node in ast.walk(function)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and "github_publication_verified" in node.value
        ]
        self.assertTrue(sql_literals)
        query = sql_literals[0]
        for field in (
            "github_publication_verify_claim_until_epoch",
            "github_publication_verified",
            "github_publication_verified_sha",
            "github_publication_verified_at",
            "github_publication_token_required",
            "github_publication_manual_review",
            "github_publication_manual_review_reason",
            "github_publication_manual_review_at",
        ):
            with self.subTest(field=field):
                self.assertIn(f"grox_orders.payload->'{field}'", query)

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




class FakeAcquire:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakeConnection:
    def __init__(self, row=None, pending=False):
        self.row = row
        self.pending = pending
        self.executed = []

    async def fetchrow(self, query, *args):
        self.claim_query = query
        self.claim_args = args
        return self.row

    async def fetchval(self, query, *args):
        self.pending_query = query
        return self.pending

    async def execute(self, query, *args):
        self.executed.append((query, args))
        return "UPDATE 1"


class FakePool:
    def __init__(self, row=None, pending=False):
        self.connection = FakeConnection(row, pending)

    def acquire(self):
        return FakeAcquire(self.connection)


class FakeSessionContext:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakeAiohttp:
    class ClientTimeout:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    def ClientSession(self, timeout=None):
        return FakeSessionContext()


def load_worker(namespace):
    source = SOURCE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "verify_uncertain_github_publications"
    )
    module = ast.fix_missing_locations(ast.Module(
        body=[
            ast.ImportFrom(
                module="__future__",
                names=[ast.alias(name="annotations")],
                level=0,
            ),
            function,
        ],
        type_ignores=[],
    ))
    exec(compile(module, str(SOURCE_PATH), "exec"), namespace)
    return namespace[function.name]


class GitHubPublicationRecoveryRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def make_worker(self, outcome=True, error=None, row=True, pending=False):
        sha = "a" * 40
        checkpoint = {
            "project_branch": "generated-projects/order_41",
            "project_commit_sha": sha,
        }
        db_row = (
            {
                "order_id": 41,
                "payload": checkpoint,
                "claim_until_epoch": "1090",
            }
            if row else None
        )
        pool = FakePool(db_row, pending)
        calls = []

        async def verify(session, api_url, headers, repo, branch, expected_sha):
            calls.append((api_url, repo, branch, expected_sha))
            if error is not None:
                raise error
            return outcome

        namespace = {
            "db_pool": pool,
            "GITHUB_TOKEN": "test-token",
            "GITHUB_REPO": "owner/projects",
            "GITHUB_API_URL": "https://api.github.com",
            "validate_github_repo": lambda value: value,
            "verify_branch_commit_read_only": verify,
            "aiohttp": FakeAiohttp(),
            "time": type("FakeTime", (), {"time": staticmethod(lambda: 1000)})(),
            "json": __import__("json"),
            "asyncio": __import__("asyncio"),
        }
        return load_worker(namespace), pool, calls, sha

    async def test_exact_sha_match_persists_verified_checkpoint_without_changing_status(self):
        worker, pool, calls, sha = self.make_worker(outcome=True)

        needs_retry = await worker()

        self.assertFalse(needs_retry)
        self.assertEqual(calls, [
            ("https://api.github.com", "owner/projects",
             "generated-projects/order_41", sha)
        ])
        self.assertEqual(len(pool.connection.executed), 1)
        query, args = pool.connection.executed[0]
        self.assertIn("'github_publication_verified', TRUE", query)
        self.assertIn("'github_publication_token_required', TRUE", query)
        self.assertNotIn("SET status", query)
        self.assertEqual(args, (41, "1090", sha))

    async def test_ref_non_match_moves_checkpoint_to_manual_review(self):
        worker, pool, _, sha = self.make_worker(outcome=False)

        needs_retry = await worker()

        self.assertFalse(needs_retry)
        query, args = pool.connection.executed[0]
        self.assertIn("'github_publication_manual_review', TRUE", query)
        self.assertIn("github_branch_ref_non_match", query)
        self.assertEqual(args, (41, "1090", sha))

    async def test_transient_api_error_releases_claim_and_remains_retryable(self):
        worker, pool, _, _ = self.make_worker(error=RuntimeError("temporary API failure"))

        needs_retry = await worker()

        self.assertTrue(needs_retry)
        self.assertEqual(len(pool.connection.executed), 1)
        query, _ = pool.connection.executed[0]
        self.assertIn("payload - 'github_publication_verify_claim_until_epoch'", query)
        self.assertNotIn("github_publication_manual_review', TRUE", query)

    async def test_invalid_branch_checkpoint_is_quarantined(self):
        worker, pool, _, _ = self.make_worker(error=ValueError("invalid branch"))

        needs_retry = await worker()

        self.assertFalse(needs_retry)
        query, _ = pool.connection.executed[0]
        self.assertIn("invalid_persisted_github_checkpoint", query)
        self.assertIn("'github_publication_manual_review', TRUE", query)

    async def test_more_pending_publications_request_another_bounded_pass(self):
        worker, pool, _, _ = self.make_worker(outcome=True, pending=True)

        needs_retry = await worker()

        self.assertTrue(needs_retry)
        self.assertEqual(len(pool.connection.executed), 1)
        self.assertIn("github_publication_verified", pool.connection.executed[0][0])

    async def test_active_claim_remains_pending_for_a_later_bounded_retry(self):
        worker, pool, _, _ = self.make_worker(row=False, pending=True)

        needs_retry = await worker()

        self.assertTrue(needs_retry)
        self.assertEqual(pool.connection.executed, [])
        # The pending probe intentionally ignores active leases so a
        # concurrent worker cannot make this durable checkpoint disappear.
        self.assertNotIn("github_publication_verify_claim_until_epoch", pool.connection.pending_query)


if __name__ == "__main__":
    unittest.main()
