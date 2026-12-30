import ast
import asyncio
import json
from pathlib import Path
import unittest

from render_deploy import render_recovery_identity_from_order


def load_function(name, namespace):
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name
    )
    module = ast.Module(
        body=[
            ast.ImportFrom(
                module="__future__",
                names=[ast.alias(name="annotations")],
                level=0,
            ),
            function,
        ],
        type_ignores=[],
    )
    exec(compile(ast.fix_missing_locations(module), str(source_path), "exec"), namespace)
    return namespace[name]


class FakeResponse:
    status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def text(self):
        return '{"owners": []}'


class FakeSession:
    def get(self, *args, **kwargs):
        return FakeResponse()


class FakeSessionContext:
    async def __aenter__(self):
        return FakeSession()

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakeAiohttp:
    class ClientTimeout:
        def __init__(self, total=None):
            self.total = total

    def ClientSession(self, timeout=None):
        return FakeSessionContext()


class FakeConnection:
    def __init__(self, rows, execute_result="UPDATE 1"):
        self.rows = rows
        self.execute_result = execute_result
        self.executed = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def fetch(self, query, *args):
        self.query = query
        self.fetch_calls = getattr(self, "fetch_calls", [])
        self.fetch_calls.append((query, args))
        pages = getattr(self, "pages", None)
        if pages is not None:
            rows = pages.pop(0) if pages else []
        else:
            self.default_fetch_count = getattr(self, "default_fetch_count", 0) + 1
            rows = self.rows if self.default_fetch_count == 1 else []
        for row in rows:
            row.setdefault("claim_until_epoch", "12345.0")
            payload = row.get("payload")
            if isinstance(payload, dict):
                payload.setdefault("project_commit_sha", "a" * 40)
        return rows

    async def fetchval(self, query, *args):
        self.pending_query = query
        self.pending_args = args
        return getattr(self, "pending_exists", False)

    async def execute(self, query, *args):
        self.executed.append((query, args))
        return self.execute_result


class FakePool:
    def __init__(self, rows, execute_result="UPDATE 1"):
        self.connection = FakeConnection(rows, execute_result)

    def acquire(self):
        return self.connection


class UnlinkedRenderReconciliationTests(unittest.IsolatedAsyncioTestCase):
    def test_outer_order_handler_preserves_precise_inner_failure_stage(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        process_order = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "process_order"
        )
        source = ast.get_source_segment(
            source_path.read_text(encoding="utf-8"), process_order
        )
        self.assertIn(
            "order.error_stage = order.error_stage or current_stage",
            source,
        )
        self.assertIn(
            "order.error_type = order.error_type or type(error).__name__",
            source,
        )

    def make_recovery_namespace(self, rows, recovered=None, reconcile_error=None):
        for row in rows:
            row.setdefault("claim_until_epoch", "12345.0")
            payload = row.get("payload")
            if isinstance(payload, dict):
                payload.setdefault("project_commit_sha", "a" * 40)
        pool = FakePool(rows)
        calls = []

        async def reconcile(*args, **kwargs):
            calls.append(kwargs)
            if reconcile_error is not None:
                raise reconcile_error
            return recovered

        triggered_commits = []

        async def trigger_commit(service_id, commit_sha):
            triggered_commits.append((service_id, commit_sha))
            return {"status": "live", "commit": {"id": commit_sha}}

        async def quarantine_invalid_orders():
            return 0

        scheduled_followups = []
        def schedule_verification(**kwargs):
            scheduled_followups.append(kwargs)

        namespace = {
            "db_pool": pool,
            "RENDER_RECOVERY_PAGE_SIZE": 1,
            "RENDER_RECOVERY_MAX_ORDERS_PER_PASS": 1,
            "RENDER_RECOVERY_QUARANTINE_BATCH_SIZE": 100,
            "mark_invalid_interrupted_render_orders_for_manual_review": quarantine_invalid_orders,
            "schedule_recovered_order_verification": schedule_verification,
            "scheduled_followups": scheduled_followups,
            "RENDER_RECOVERY_ORDER_TIMEOUT_SECONDS": 120,
            "RECOVERY_CLAIM_LEASE_MINUTES": 20,
            "RENDER_API_KEY": "test-render-key",
            "GITHUB_REPO": "owner/projects",
            "aiohttp": FakeAiohttp(),
            "json": json,
            "re": __import__("re"),
            "asyncio": asyncio,
            "validate_github_repo": lambda value: value,
            "render_owner_id_from_response": lambda body: "owner-id",
            "render_recovery_identity_from_order": lambda payload: {
                "service_name": payload["render_service_name"],
                "branch": payload["project_branch"],
                "root_dir": payload["project_repo_path"],
            },
            "reconcile_render_service": reconcile,
            "trigger_render_commit_deploy": trigger_commit,
            "triggered_commits": triggered_commits,
            "render_recovery_payload_updates": lambda service_id, url: {
                "render_service_id": service_id,
                "deployment_url": url,
            },
        }
        function = load_function("recover_unlinked_render_services", namespace)
        return function, namespace, pool, calls

    async def test_malformed_interrupted_render_payload_is_quarantined(self):
        pool = FakePool([])
        pool.connection.rows = [
            {"order_id": 3018, "review_reason": "payload_not_object"},
            {"order_id": 3019, "review_reason": "invalid_render_identity"},
        ]
        namespace = {"db_pool": pool, "RENDER_RECOVERY_QUARANTINE_BATCH_SIZE": 100}
        function = load_function(
            "mark_invalid_interrupted_render_orders_for_manual_review", namespace
        )

        quarantined = await function()

        self.assertEqual(quarantined, 2)
        query = pool.connection.query
        self.assertIn("status = 'INTERRUPTED'", query)
        self.assertIn("FOR UPDATE OF candidate SKIP LOCKED", query)
        self.assertIn("render_recovery_original_payload", query)
        self.assertIn("payload_not_object", query)
        self.assertIn("interrupted_before_render_identity", query)
        self.assertIn("render_service_name", query)
        self.assertIn("render_recovery_manual_review", query)
        self.assertIn("ORDER BY candidate.order_id ASC", query)
        self.assertIn("LIMIT $1", query)
        self.assertEqual(pool.connection.fetch_calls[0][1], (100,))

    async def test_orders_without_render_identity_are_manual_review_candidates(self):
        pool = FakePool([])
        namespace = {"db_pool": pool, "RENDER_RECOVERY_QUARANTINE_BATCH_SIZE": 100}
        function = load_function(
            "mark_invalid_interrupted_render_orders_for_manual_review", namespace
        )

        self.assertEqual(await function(), 0)
        query = pool.connection.query
        self.assertIn("interrupted_before_render_identity", query)
        self.assertIn("NOT (candidate.payload ?| ARRAY[", query)

    async def test_valid_sandbox_checkpoint_is_excluded_from_render_quarantine(self):
        pool = FakePool([])
        namespace = {"db_pool": pool, "RENDER_RECOVERY_QUARANTINE_BATCH_SIZE": 100}
        function = load_function(
            "mark_invalid_interrupted_render_orders_for_manual_review", namespace
        )

        self.assertEqual(await function(), 0)
        query = pool.connection.query
        self.assertIn("sandbox_status", query)
        self.assertIn("sandbox_request_id", query)
        self.assertIn("project_commit_sha", query)
        self.assertIn("^[a-f0-9]{32}$", query)
        self.assertIn("^[a-f0-9]{40}$", query)
        self.assertGreaterEqual(query.count("sandbox_status"), 2)
        render_identity_branch = query[query.index("candidate.payload ?| ARRAY[", query.index("candidate.payload ?| ARRAY[") + 1):]
        self.assertIn("AND NOT (", render_identity_branch)
        self.assertIn("^[a-f0-9]{32}$", render_identity_branch)
        self.assertIn("^[a-f0-9]{40}$", render_identity_branch)

    async def test_quarantine_runs_even_when_render_credentials_are_missing(self):
        calls = []

        async def quarantine():
            calls.append("quarantined")
            return 1

        namespace = {
            "db_pool": object(),
            "RENDER_API_KEY": None,
            "GITHUB_REPO": None,
            "mark_invalid_interrupted_render_orders_for_manual_review": quarantine,
        }
        function = load_function("recover_unlinked_render_services", namespace)

        result = await function()

        self.assertFalse(result)
        self.assertEqual(calls, ["quarantined"])

    async def test_full_quarantine_batch_requests_another_bounded_pass(self):
        function, namespace, _, _ = self.make_recovery_namespace([])

        async def quarantine_full_batch():
            return namespace["RENDER_RECOVERY_QUARANTINE_BATCH_SIZE"]

        namespace["mark_invalid_interrupted_render_orders_for_manual_review"] = quarantine_full_batch
        function = load_function("recover_unlinked_render_services", namespace)

        needs_retry = await function()

        self.assertTrue(needs_retry)
        self.assertEqual(namespace["scheduled_followups"], [{"force_followup": True}])

    async def test_missing_service_is_marked_for_bounded_retry(self):
        row = {
            "order_id": 3010,
            "payload": {
                "render_service_name": "grox-order-3010-abcdef",
                "project_branch": "generated-projects/order_3010_abcdef",
                "project_repo_path": "generated_projects/order_3010_abcdef",
            },
        }
        function, _, _, calls = self.make_recovery_namespace([row], recovered=None)

        needs_retry = await function()

        self.assertTrue(needs_retry)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["service_name"], "grox-order-3010-abcdef")

    async def test_leased_recovery_orders_remain_pending_for_retry(self):
        function, _, pool, calls = self.make_recovery_namespace([], recovered=None)
        pool.connection.pending_exists = True

        needs_retry = await function()

        self.assertTrue(needs_retry)
        self.assertIn("status = 'INTERRUPTED'", pool.connection.pending_query)
        self.assertIn("render_service_name", pool.connection.pending_query)
        self.assertIn("project_repo_path", pool.connection.pending_query)
        self.assertIn("project_branch", pool.connection.pending_query)
        self.assertNotIn("> EXTRACT(EPOCH FROM NOW())", pool.connection.pending_query)
        self.assertEqual(pool.connection.pending_args, ())
        self.assertEqual(calls, [])

    async def test_no_unlinked_orders_does_not_request_retry(self):
        function, _, pool, calls = self.make_recovery_namespace([], recovered=None)

        needs_retry = await function()

        self.assertFalse(needs_retry)
        self.assertEqual(calls, [])
        self.assertIn("render_recovery_last_checked_at_epoch", pool.connection.query)
        self.assertIn("ORDER BY CASE", pool.connection.query)
        self.assertIn("updated_at ASC NULLS FIRST, order_id ASC", pool.connection.query)
        self.assertIn("LIMIT $1", pool.connection.query)
        self.assertEqual(pool.connection.fetch_calls[0][1], (1, 20))

    async def test_recovered_service_is_persisted_and_does_not_request_retry(self):
        row = {
            "order_id": 3011,
            "claim_until_epoch": "12345.0",
            "payload": {
                "render_service_name": "grox-order-3011-abcdef",
                "project_branch": "generated-projects/order_3011_abcdef",
                "project_repo_path": "generated_projects/order_3011_abcdef",
            },
        }
        function, _, pool, _ = self.make_recovery_namespace(
            [row],
            recovered={"id": "srv-3011", "url": "https://service.onrender.com"},
        )

        needs_retry = await function()

        self.assertFalse(needs_retry)
        self.assertEqual(len(pool.connection.executed), 2)
        self.assertIn("DEPLOYMENT_RECOVERED", pool.connection.executed[0][0])
        release_query, release_args = pool.connection.executed[1]
        self.assertIn("render_recovery_claim_until_epoch", release_query)
        self.assertNotIn("updated_at = NOW()", release_query)
        self.assertEqual(release_args, (3011, "12345.0"))
        query, args = pool.connection.executed[0]
        self.assertIn("AND (status = 'INTERRUPTED' OR", query)
        self.assertIn("payload->>'render_recovery_claim_until_epoch' = $4", query)
        self.assertIn("payload->>'render_service_name' = $5", query)
        self.assertIn("payload->>'project_branch' = $6", query)
        self.assertIn("payload->>'project_repo_path' = $7", query)
        self.assertIn("> EXTRACT(EPOCH FROM NOW())", query)
        self.assertEqual(args[0], 3011)
        self.assertEqual(args[2], "")
        self.assertEqual(args[3], "12345.0")

    async def test_error_after_render_identity_persistence_is_reconciled(self):
        row = {
            "order_id": 3020,
            "status": "ERROR",
            "claim_until_epoch": "12346.0",
            "payload": {
                "error_stage": "persist_render_identity",
                "render_service_name": "grox-order-3020-abcdef",
                "project_branch": "generated-projects/order_3020_abcdef",
                "project_repo_path": "generated_projects/order_3020_abcdef",
                "render_service_id": "srv-3020",
            },
        }
        function, namespace, pool, calls = self.make_recovery_namespace(
            [row],
            recovered={"id": "srv-3020", "url": "https://service.onrender.com"},
        )

        needs_retry = await function()

        self.assertFalse(needs_retry)
        self.assertEqual(len(calls), 1)
        self.assertEqual(namespace["triggered_commits"], [("srv-3020", "a" * 40)])
        recovery_query, _args = pool.connection.executed[0]
        self.assertIn("status = 'ERROR'", recovery_query)
        self.assertIn("persist_render_identity", recovery_query)
        self.assertIn("SET status = 'DEPLOYMENT_RECOVERED'", recovery_query)

    async def test_error_recovery_without_commit_sha_is_quarantined(self):
        row = {
            "order_id": 3021,
            "status": "ERROR",
            "claim_until_epoch": "12347.0",
            "payload": {
                "error_stage": "persist_render_identity",
                "render_service_name": "grox-order-3021-abcdef",
                "project_branch": "generated-projects/order_3021_abcdef",
                "project_repo_path": "generated_projects/order_3021_abcdef",
                "project_commit_sha": "",
            },
        }
        function, namespace, pool, calls = self.make_recovery_namespace(
            [row],
            recovered={"id": "srv-3021", "url": "https://service.onrender.com"},
        )

        needs_retry = await function()

        self.assertFalse(needs_retry)
        self.assertEqual(calls, [])
        self.assertEqual(namespace["triggered_commits"], [])
        quarantine_query, _args = pool.connection.executed[0]
        self.assertIn("missing_or_invalid_commit_sha", quarantine_query)

    async def test_recovery_reads_multiple_bounded_pages(self):
        def row(order_id):
            return {
                "order_id": order_id,
                "payload": {
                    "render_service_name": f"grox-order-{order_id}-abcdef",
                    "project_branch": f"generated-projects/order_{order_id}_abcdef",
                    "project_repo_path": f"generated_projects/order_{order_id}_abcdef",
                },
            }

        function, _, pool, calls = self.make_recovery_namespace(
            [row(3010)], recovered={"id": "srv", "url": "https://service.onrender.com"}
        )
        pool.connection.pages = [[row(3010)], [row(3020)]]
        function.__globals__["RENDER_RECOVERY_PAGE_SIZE"] = 1
        function.__globals__["RENDER_RECOVERY_MAX_ORDERS_PER_PASS"] = 2
        needs_retry = await function()

        self.assertFalse(needs_retry)
        self.assertEqual([call["service_name"] for call in calls], [
            "grox-order-3010-abcdef", "grox-order-3020-abcdef"
        ])
        self.assertEqual([args for _, args in pool.connection.fetch_calls], [(1, 20), (1, 20)])
        self.assertTrue(all(args == (1, 20) for _, args in pool.connection.fetch_calls))
        self.assertTrue(all("render_recovery_last_checked_at_epoch" in query for query, _ in pool.connection.fetch_calls))
        self.assertTrue(all("updated_at ASC NULLS FIRST, order_id ASC" in query for query, _ in pool.connection.fetch_calls))
        self.assertTrue(all("FOR UPDATE SKIP LOCKED" in query for query, _ in pool.connection.fetch_calls))
        self.assertTrue(all("render_recovery_claim_until_epoch" in query for query, _ in pool.connection.fetch_calls))

    async def test_recovery_caps_each_pass_and_leaves_remaining_orders_pending(self):
        def row(order_id):
            return {
                "order_id": order_id,
                "payload": {
                    "render_service_name": f"grox-order-{order_id}-abcdef",
                    "project_branch": f"generated-projects/order_{order_id}_abcdef",
                    "project_repo_path": f"generated_projects/order_{order_id}_abcdef",
                },
            }

        function, _, pool, calls = self.make_recovery_namespace(
            [row(3010)],
            recovered={"id": "srv", "url": "https://service.onrender.com"},
        )
        function.__globals__["RENDER_RECOVERY_MAX_ORDERS_PER_PASS"] = 2
        pool.connection.pages = [[row(3010)], [row(3020)], [row(3030)]]
        pool.connection.pending_exists = True

        needs_retry = await function()

        self.assertTrue(needs_retry)
        self.assertEqual(len(calls), 2)
        self.assertEqual(
            [args for _, args in pool.connection.fetch_calls],
            [(1, 20), (1, 20)],
        )
        self.assertEqual(pool.connection.pending_args, ())
        self.assertIn("status = 'INTERRUPTED'", pool.connection.pending_query)

    async def test_invalid_persisted_identity_is_logged_and_left_for_manual_review(self):
        rows = [
            {"order_id": 3014, "payload": "{not-json"},
            {
                "order_id": 3015,
                "payload": {
                    "render_service_name": "grox-order-3015-abcdef",
                    "project_branch": "",
                    "project_repo_path": "generated_projects/order_3015_abcdef",
                },
            },
        ]
        function, _, pool, calls = self.make_recovery_namespace(rows, recovered=None)
        function.__globals__["render_recovery_identity_from_order"] = render_recovery_identity_from_order
        function.__globals__["RENDER_RECOVERY_MAX_ORDERS_PER_PASS"] = 2

        needs_retry = await function()

        self.assertFalse(needs_retry)
        self.assertEqual(calls, [])
        manual_review_updates = [
            (query, args) for query, args in pool.connection.executed
            if "render_recovery_manual_review" in query
        ]
        self.assertEqual(len(manual_review_updates), 1)
        self.assertEqual(manual_review_updates[0][1], (3015, "12345.0"))
        self.assertIn("invalid_render_identity", manual_review_updates[0][0])
        self.assertIn("payload->>'render_recovery_claim_until_epoch' = $2", manual_review_updates[0][0])

    async def test_cancellation_releases_current_recovery_claim(self):
        row = {
            "order_id": 3016,
            "claim_until_epoch": "67890.0",
            "payload": {
                "render_service_name": "grox-order-3016-abcdef",
                "project_branch": "generated-projects/order_3016_abcdef",
                "project_repo_path": "generated_projects/order_3016_abcdef",
            },
        }
        function, _, pool, _ = self.make_recovery_namespace([row])

        async def cancel_reconciliation(*args, **kwargs):
            raise asyncio.CancelledError()

        function.__globals__["reconcile_render_service"] = cancel_reconciliation

        with self.assertRaises(asyncio.CancelledError):
            await function()

        release_calls = [
            (query, args) for query, args in pool.connection.executed
            if "render_recovery_claim_until_epoch" in query
        ]
        self.assertEqual(len(release_calls), 1)
        self.assertEqual(release_calls[0][1], (3016, "67890.0"))
        self.assertIn(
            "payload->>'render_recovery_claim_until_epoch' = $2",
            release_calls[0][0],
        )

    async def test_render_reconciliation_timeout_requests_retry_and_releases_claim(self):
        row = {
            "order_id": 3017,
            "claim_until_epoch": "67891.0",
            "payload": {
                "render_service_name": "grox-order-3017-abcdef",
                "project_branch": "generated-projects/order_3017_abcdef",
                "project_repo_path": "generated_projects/order_3017_abcdef",
            },
        }
        function, namespace, pool, calls = self.make_recovery_namespace([row])
        namespace["RENDER_RECOVERY_ORDER_TIMEOUT_SECONDS"] = 0

        needs_retry = await function()

        self.assertTrue(needs_retry)
        self.assertEqual(calls, [])
        self.assertEqual(len(pool.connection.executed), 1)
        release_query, release_args = pool.connection.executed[0]
        self.assertIn("render_recovery_claim_until_epoch", release_query)
        self.assertEqual(release_args, (3017, "67891.0"))

    async def test_transient_render_lookup_error_requests_bounded_retry(self):
        row = {
            "order_id": 3012,
            "payload": {
                "render_service_name": "grox-order-3012-abcdef",
                "project_branch": "generated-projects/order_3012_abcdef",
                "project_repo_path": "generated_projects/order_3012_abcdef",
            },
        }
        function, _, pool, calls = self.make_recovery_namespace(
            [row],
            reconcile_error=RuntimeError("temporary Render API failure"),
        )

        needs_retry = await function()

        self.assertTrue(needs_retry)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(pool.connection.executed), 1)
        self.assertIn("SET payload = payload - 'render_recovery_claim_until_epoch'",
                      pool.connection.executed[0][0])

    async def test_mismatched_persisted_service_id_is_never_overwritten(self):
        row = {
            "order_id": 3013,
            "payload": {
                "render_service_name": "grox-order-3013-abcdef",
                "project_branch": "generated-projects/order_3013_abcdef",
                "project_repo_path": "generated_projects/order_3013_abcdef",
                "render_service_id": "srv-original",
            },
        }
        function, _, pool, _ = self.make_recovery_namespace(
            [row],
            recovered={"id": "srv-different", "url": "https://service.onrender.com"},
        )

        needs_retry = await function()

        self.assertFalse(needs_retry)
        manual_review_updates = [
            (query, args) for query, args in pool.connection.executed
            if "render_recovery_manual_review" in query
        ]
        self.assertEqual(len(manual_review_updates), 1)
        self.assertEqual(manual_review_updates[0][1], (3013, "12345.0", "srv-original"))
        self.assertIn("render_service_id_mismatch", manual_review_updates[0][0])
        self.assertIn("payload->>'render_recovery_claim_until_epoch' = $2", manual_review_updates[0][0])

    async def test_retry_worker_repeats_reconciliation_after_temporary_not_found(self):
        recovery_results = iter([True, False])
        calls = []
        delays = []

        class FakeAsyncio:
            CancelledError = asyncio.CancelledError

            async def sleep(self, delay):
                delays.append(delay)

        async def recover():
            result = next(recovery_results)
            calls.append(result)
            return result

        async def verify():
            return False

        namespace = {
            "RECOVERED_ORDER_VERIFY_MAX_ATTEMPTS": 3,
            "RECOVERED_ORDER_VERIFY_RETRY_DELAYS": (0, 0),
            "discord_ready": True,
            "db_pool": object(),
            "recover_uncertain_github_publications": lambda: asyncio.sleep(0, result=False),
            "recover_interrupted_sandbox_checkpoints": lambda: asyncio.sleep(0, result=False),
            "recover_unlinked_render_services": recover,
            "verify_recovered_render_orders": verify,
            "asyncio": FakeAsyncio(),
        }
        function = load_function("run_recovered_order_verification_with_retries", namespace)

        await function()

        self.assertEqual(calls, [True, False])
        self.assertEqual(delays, [0])


if __name__ == "__main__":
    unittest.main()
