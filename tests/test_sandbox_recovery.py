"""Safety tests for observing interrupted Sandbox checkpoints without replaying dispatch."""

import ast
import asyncio
import json
from pathlib import Path
import time
import types
import unittest


def load_recovery_function(namespace):
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "recover_interrupted_sandbox_checkpoints"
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
    return namespace[function.name]




def production_save_order_sql():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "save_order"
    )
    for node in ast.walk(function):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "execute"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and "ON CONFLICT (order_id)" in node.args[0].value
        ):
            return node.args[0].value
    raise AssertionError("Could not locate production save_order upsert SQL.")

class FakeConnection:
    def __init__(self, payload, execute_result="UPDATE 1", *, return_row=True, pending_exists=False):
        self.payload = payload
        self.execute_result = execute_result
        self.return_row = return_row
        self.pending_exists = pending_exists
        self.fetchrow_calls = []
        self.fetchval_calls = []
        self.execute_calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def fetchrow(self, query, *args):
        self.fetchrow_calls.append((query, args))
        if not self.return_row:
            return None
        payload = dict(self.payload)
        payload["sandbox_recovery_claim_until_epoch"] = args[0] + args[1]
        self.claimed_payload = payload
        return {"order_id": 41, "payload": payload}

    async def fetchval(self, query, *args):
        self.fetchval_calls.append((query, args))
        return self.pending_exists

    async def execute(self, query, *args):
        self.execute_calls.append((query, args))
        return self.execute_result


class FakePool:
    def __init__(self, connection):
        self.connection = connection

    def acquire(self):
        return self.connection


class FakeClientSession:
    def __init__(self, **kwargs):
        self.timeout = kwargs.get("timeout")

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class SandboxRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def make_namespace(self, *, result=None, error=None, execute_result="UPDATE 1",
                       token="github-test-token", return_row=True, pending_exists=False):
        payload = {
            "sandbox_status": "UNKNOWN",
            "sandbox_request_id": "a" * 32,
            "project_commit_sha": "b" * 40,
            "project_repo_path": "generated_projects/order_41",
            "project_branch": "generated-projects/order_41",
            "render_service_name": None,
            "render_service_id": None,
            "sandbox_recovery_claim_until_epoch": 12345,
        }
        connection = FakeConnection(
            payload, execute_result, return_row=return_row, pending_exists=pending_exists
        )
        pool = FakePool(connection)
        calls = []

        async def observe(*args, **kwargs):
            calls.append((args, kwargs))
            if error:
                raise error
            return result or {
                "success": True,
                "run_id": 9876,
                "run_url": "https://github.com/example/repo/actions/runs/9876",
            }

        namespace = {
            "asyncio": asyncio,
            "json": json,
            "time": time,
            "aiohttp": types.SimpleNamespace(
                ClientSession=FakeClientSession,
                ClientTimeout=lambda **kwargs: kwargs,
            ),
            "db_pool": pool,
            "GITHUB_TOKEN": token,
            "GITHUB_REPO": "example/repo",
            "GITHUB_API_URL": "https://api.github.com",
            "SANDBOX_RECOVERY_CLAIM_SECONDS": 180,
            "SANDBOX_RECOVERY_OBSERVE_TIMEOUT_SECONDS": 25,
            "validate_github_repo": lambda value: value,
            "validate_sandbox_reference": lambda *args: None,
            "run_generated_project_self_test": observe,
        }
        function = load_recovery_function(namespace)
        return function, connection, calls

    async def test_observes_existing_run_without_dispatch_and_quarantines_deployment(self):
        function, connection, calls = self.make_namespace()

        needs_retry = await function()

        self.assertTrue(needs_retry)
        self.assertEqual(len(calls), 1)
        self.assertIs(calls[0][1]["dispatch"], False)
        self.assertEqual(calls[0][1]["timeout_seconds"], 25)
        claim_sql = connection.fetchrow_calls[0][0]
        self.assertIn("FOR UPDATE SKIP LOCKED", claim_sql)
        self.assertIn("sandbox_recovery_last_checked_at_epoch", claim_sql)
        self.assertNotIn("updated_at = NOW()", claim_sql)
        update_sql, update_args = connection.execute_calls[0]
        self.assertIn("sandbox_status", update_sql)
        self.assertIn("sandbox_recovery_manual_review", update_sql)
        self.assertIn("AND status IN ('INTERRUPTED', 'ERROR')", update_sql)
        self.assertNotIn("SET status", update_sql)
        self.assertEqual(update_args[2], "PASSED")
        self.assertEqual(update_args[3], 9876)
        self.assertEqual(update_args[6], str(connection.claimed_payload["sandbox_recovery_claim_until_epoch"]))
        self.assertIn("sandbox_recovery_claim_until_epoch' = $7", update_sql)
        self.assertIn("sandbox_recovery_manual_review' IS DISTINCT FROM 'true'", update_sql)
        self.assertIn("deployment_not_resumed_token_unavailable", update_args[5])

    async def test_invalid_reference_from_observer_is_quarantined_with_race_guards(self):
        function, connection, calls = self.make_namespace(
            error=ValueError("Invalid generated project path")
        )

        needs_retry = await function()

        self.assertTrue(needs_retry)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(connection.execute_calls), 1)
        query, args = connection.execute_calls[0]
        self.assertIn("invalid_persisted_sandbox_checkpoint", query)
        self.assertIn("AND status IN ('INTERRUPTED', 'ERROR')", query)
        self.assertIn("sandbox_recovery_manual_review' IS DISTINCT FROM 'true'", query)
        self.assertEqual(
            args,
            (41, "a" * 32, str(connection.claimed_payload["sandbox_recovery_claim_until_epoch"])),
        )

    async def test_unfinished_or_unavailable_run_releases_claim_and_retries_observation(self):
        function, connection, calls = self.make_namespace(error=TimeoutError())

        needs_retry = await function()

        self.assertTrue(needs_retry)
        self.assertEqual(len(calls), 1)
        self.assertIs(calls[0][1]["dispatch"], False)
        self.assertEqual(len(connection.execute_calls), 1)
        release_sql, release_args = connection.execute_calls[0]
        self.assertIn("payload - 'sandbox_recovery_claim_until_epoch'", release_sql)
        self.assertIn("sandbox_recovery_claim_until_epoch' = $3", release_sql)
        self.assertNotIn("updated_at = NOW()", release_sql)
        self.assertEqual(release_args[2], str(connection.claimed_payload["sandbox_recovery_claim_until_epoch"]))

    async def test_invalid_run_identity_is_quarantined_not_retried(self):
        function, connection, calls = self.make_namespace(
            error=ValueError("GitHub sandbox run response omitted a valid run ID")
        )

        needs_retry = await function()

        self.assertTrue(needs_retry)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(connection.execute_calls), 1)
        quarantine_sql, quarantine_args = connection.execute_calls[0]
        self.assertIn("invalid_persisted_sandbox_checkpoint", quarantine_sql)
        self.assertIn("'sandbox_recovery_manual_review', TRUE", quarantine_sql)
        self.assertIn("sandbox_recovery_claim_until_epoch' = $3", quarantine_sql)
        self.assertEqual(quarantine_args[2], str(connection.claimed_payload["sandbox_recovery_claim_until_epoch"]))

    def test_save_order_preserves_sandbox_recovery_lease_and_fairness_metadata(self):
        sql = production_save_order_sql()
        for key in (
            "sandbox_recovery_claim_until_epoch",
            "sandbox_recovery_last_checked_at_epoch",
            "sandbox_recovery_manual_review",
            "sandbox_recovery_manual_review_reason",
            "sandbox_recovery_manual_review_at",
        ):
            with self.subTest(key=key):
                self.assertIn(key, sql)

    async def test_claim_query_recovers_malformed_and_overflowed_lease_values(self):
        function, connection, calls = self.make_namespace()

        needs_retry = await function()

        self.assertTrue(needs_retry)
        self.assertEqual(len(calls), 1)
        claim_sql = connection.fetchrow_calls[0][0]
        self.assertIn("sandbox_recovery_claim_until_epoch' !~ '^[0-9]{1,18}        function, connection, calls = self.make_namespace(
            return_row=False, pending_exists=True
        )

        needs_retry = await function()

        self.assertTrue(needs_retry)
        self.assertEqual(calls, [])
        self.assertEqual(len(connection.fetchval_calls), 1)
        pending_sql = connection.fetchval_calls[0][0]
        self.assertIn("sandbox_request_id", pending_sql)
        self.assertNotIn("sandbox_recovery_claim_until_epoch", pending_sql)
        self.assertEqual(connection.execute_calls, [])

    async def test_empty_sandbox_recovery_queue_stops_retrying(self):
        function, connection, calls = self.make_namespace(
            return_row=False, pending_exists=False
        )

        needs_retry = await function()

        self.assertFalse(needs_retry)
        self.assertEqual(calls, [])
        self.assertEqual(len(connection.fetchval_calls), 1)

    async def test_invalid_persisted_reference_is_quarantined_not_retried_forever(self):
        function, connection, calls = self.make_namespace(
            error=ValueError("Invalid generated project path")
        )

        needs_retry = await function()

        self.assertTrue(needs_retry)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(connection.execute_calls), 1)
        query, args = connection.execute_calls[0]
        self.assertIn("invalid_persisted_sandbox_checkpoint", query)
        self.assertIn("sandbox_recovery_manual_review", query)
        self.assertIn("AND status IN ('INTERRUPTED', 'ERROR')", query)
        self.assertIn("sandbox_recovery_manual_review' IS DISTINCT FROM 'true'", query)
        self.assertEqual(
            args,
            (41, "a" * 32, str(connection.claimed_payload["sandbox_recovery_claim_until_epoch"])),
        )

    async def test_missing_github_credentials_does_not_claim_or_mutate_orders(self):
        function, connection, _calls = self.make_namespace(token="")

        needs_retry = await function()

        self.assertFalse(needs_retry)
        self.assertEqual(connection.fetchrow_calls, [])
        self.assertEqual(connection.execute_calls, [])


if __name__ == "__main__":
    unittest.main()
", claim_sql)
        self.assertIn("sandbox_recovery_claim_until_epoch' ~ '^[0-9]{1,18}        function, connection, calls = self.make_namespace(
            return_row=False, pending_exists=True
        )

        needs_retry = await function()

        self.assertTrue(needs_retry)
        self.assertEqual(calls, [])
        self.assertEqual(len(connection.fetchval_calls), 1)
        pending_sql = connection.fetchval_calls[0][0]
        self.assertIn("sandbox_request_id", pending_sql)
        self.assertNotIn("sandbox_recovery_claim_until_epoch", pending_sql)
        self.assertEqual(connection.execute_calls, [])

    async def test_empty_sandbox_recovery_queue_stops_retrying(self):
        function, connection, calls = self.make_namespace(
            return_row=False, pending_exists=False
        )

        needs_retry = await function()

        self.assertFalse(needs_retry)
        self.assertEqual(calls, [])
        self.assertEqual(len(connection.fetchval_calls), 1)

    async def test_invalid_persisted_reference_is_quarantined_not_retried_forever(self):
        function, connection, calls = self.make_namespace(
            error=ValueError("Invalid generated project path")
        )

        needs_retry = await function()

        self.assertTrue(needs_retry)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(connection.execute_calls), 1)
        query, args = connection.execute_calls[0]
        self.assertIn("invalid_persisted_sandbox_checkpoint", query)
        self.assertIn("sandbox_recovery_manual_review", query)
        self.assertIn("AND status IN ('INTERRUPTED', 'ERROR')", query)
        self.assertIn("sandbox_recovery_manual_review' IS DISTINCT FROM 'true'", query)
        self.assertEqual(
            args,
            (41, "a" * 32, str(connection.claimed_payload["sandbox_recovery_claim_until_epoch"])),
        )

    async def test_missing_github_credentials_does_not_claim_or_mutate_orders(self):
        function, connection, _calls = self.make_namespace(token="")

        needs_retry = await function()

        self.assertFalse(needs_retry)
        self.assertEqual(connection.fetchrow_calls, [])
        self.assertEqual(connection.execute_calls, [])


if __name__ == "__main__":
    unittest.main()
", claim_sql)
        self.assertNotIn("~ '^[0-9]+        function, connection, calls = self.make_namespace(
            return_row=False, pending_exists=True
        )

        needs_retry = await function()

        self.assertTrue(needs_retry)
        self.assertEqual(calls, [])
        self.assertEqual(len(connection.fetchval_calls), 1)
        pending_sql = connection.fetchval_calls[0][0]
        self.assertIn("sandbox_request_id", pending_sql)
        self.assertNotIn("sandbox_recovery_claim_until_epoch", pending_sql)
        self.assertEqual(connection.execute_calls, [])

    async def test_empty_sandbox_recovery_queue_stops_retrying(self):
        function, connection, calls = self.make_namespace(
            return_row=False, pending_exists=False
        )

        needs_retry = await function()

        self.assertFalse(needs_retry)
        self.assertEqual(calls, [])
        self.assertEqual(len(connection.fetchval_calls), 1)

    async def test_invalid_persisted_reference_is_quarantined_not_retried_forever(self):
        function, connection, calls = self.make_namespace(
            error=ValueError("Invalid generated project path")
        )

        needs_retry = await function()

        self.assertTrue(needs_retry)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(connection.execute_calls), 1)
        query, args = connection.execute_calls[0]
        self.assertIn("invalid_persisted_sandbox_checkpoint", query)
        self.assertIn("sandbox_recovery_manual_review", query)
        self.assertIn("AND status IN ('INTERRUPTED', 'ERROR')", query)
        self.assertIn("sandbox_recovery_manual_review' IS DISTINCT FROM 'true'", query)
        self.assertEqual(
            args,
            (41, "a" * 32, str(connection.claimed_payload["sandbox_recovery_claim_until_epoch"])),
        )

    async def test_missing_github_credentials_does_not_claim_or_mutate_orders(self):
        function, connection, _calls = self.make_namespace(token="")

        needs_retry = await function()

        self.assertFalse(needs_retry)
        self.assertEqual(connection.fetchrow_calls, [])
        self.assertEqual(connection.execute_calls, [])


if __name__ == "__main__":
    unittest.main()
", claim_sql)

    async def test_pending_probe_keeps_retry_alive_when_claim_is_not_available(self):
        function, connection, calls = self.make_namespace(
            return_row=False, pending_exists=True
        )

        needs_retry = await function()

        self.assertTrue(needs_retry)
        self.assertEqual(calls, [])
        self.assertEqual(len(connection.fetchval_calls), 1)
        pending_sql = connection.fetchval_calls[0][0]
        self.assertIn("sandbox_request_id", pending_sql)
        self.assertNotIn("sandbox_recovery_claim_until_epoch", pending_sql)
        self.assertEqual(connection.execute_calls, [])

    async def test_empty_sandbox_recovery_queue_stops_retrying(self):
        function, connection, calls = self.make_namespace(
            return_row=False, pending_exists=False
        )

        needs_retry = await function()

        self.assertFalse(needs_retry)
        self.assertEqual(calls, [])
        self.assertEqual(len(connection.fetchval_calls), 1)

    async def test_invalid_persisted_reference_is_quarantined_not_retried_forever(self):
        function, connection, calls = self.make_namespace(
            error=ValueError("Invalid generated project path")
        )

        needs_retry = await function()

        self.assertTrue(needs_retry)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(connection.execute_calls), 1)
        query, args = connection.execute_calls[0]
        self.assertIn("invalid_persisted_sandbox_checkpoint", query)
        self.assertIn("sandbox_recovery_manual_review", query)
        self.assertIn("AND status IN ('INTERRUPTED', 'ERROR')", query)
        self.assertIn("sandbox_recovery_manual_review' IS DISTINCT FROM 'true'", query)
        self.assertEqual(
            args,
            (41, "a" * 32, str(connection.claimed_payload["sandbox_recovery_claim_until_epoch"])),
        )

    async def test_missing_github_credentials_does_not_claim_or_mutate_orders(self):
        function, connection, _calls = self.make_namespace(token="")

        needs_retry = await function()

        self.assertFalse(needs_retry)
        self.assertEqual(connection.fetchrow_calls, [])
        self.assertEqual(connection.execute_calls, [])


if __name__ == "__main__":
    unittest.main()
