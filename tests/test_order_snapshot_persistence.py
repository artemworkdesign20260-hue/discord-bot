"""Regression coverage for stale Order snapshots racing durable DB recovery state."""

import ast
import json
import os
from pathlib import Path
import unittest
import uuid

try:
    import asyncpg
except ImportError:
    asyncpg = None


def production_save_order_sql():
    source = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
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
    raise AssertionError("Could not locate the production save_order upsert SQL.")


@unittest.skipUnless(
    asyncpg is not None and os.getenv("GROX_TEST_DATABASE_URL"),
    "requires asyncpg and GROX_TEST_DATABASE_URL",
)
class OrderSnapshotPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_stale_snapshot_preserves_recovery_markers_and_forward_status(self):
        connection = await asyncpg.connect(os.environ["GROX_TEST_DATABASE_URL"])
        schema = f"grox_order_snapshot_{uuid.uuid4().hex}"

        try:
            await connection.execute(f'CREATE SCHEMA "{schema}"')
            await connection.execute(f'SET search_path TO "{schema}", public')
            await connection.execute(
                "CREATE TABLE grox_orders ("
                "order_id BIGINT PRIMARY KEY, discord_message_id BIGINT NOT NULL, "
                "client_id BIGINT NOT NULL, status TEXT NOT NULL, "
                "payload JSONB NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())"
            )
            await connection.execute(
                "INSERT INTO grox_orders "
                "(order_id, discord_message_id, client_id, status, payload) VALUES "
                "(1, 101, 201, 'COMPLETED', "
                "jsonb_build_object('render_recovery_manual_review', true, "
                "'render_recovery_manual_review_reason', 'invalid_render_identity', "
                "'render_recovery_claim_until_epoch', 9999999999)), "
                "(2, 102, 202, 'DEPLOYMENT_RECOVERED', "
                "jsonb_build_object('recovered_verify_manual_review', true, "
                "'recovered_verify_manual_review_reason', 'discord_thread_not_found', "
                "'recovered_verify_claim_until_epoch', 9999999999)), "
                "(3, 103, 203, 'CANCELLED', jsonb_build_object("
                "'order_id', 3, 'discord_message_id', 103, 'client_id', 203, "
                "'status', 'CANCELLED', 'thread_id', 303, "
                "'render_service_name', 'grox-order-3', "
                "'project_repo_path', 'generated_projects/order_3', "
                "'project_branch', 'generated-projects/order_3', "
                "'project_commit_sha', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', "
                "'sandbox_request_id', 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb', "
                "'sandbox_run_id', 12345, "
                "'sandbox_run_url', 'https://github.com/owner/projects/actions/runs/12345', "
                "'sandbox_status', 'PASSED', "
                "'render_service_id', 'srv-order-3', "
                "'deployment_url', 'https://order-3.onrender.com')), "
                "(4, 104, 204, 'EXPIRED', jsonb_build_object('sandbox_status', 'FAILED')), "
                "(5, 105, 205, 'UNSUPPORTED', '{}'::jsonb), "
                "(6, 106, 206, 'ERROR', '{}'::jsonb), "
                "(7, 107, 207, 'IN_PROGRESS', jsonb_build_object("
                "'order_id', 7, 'discord_message_id', 107, 'client_id', 207, "
                "'status', 'IN_PROGRESS', 'thread_id', 0, "
                "'render_service_name', NULL, 'project_repo_path', NULL, "
                "'project_branch', NULL, 'render_service_id', NULL, "
                "'deployment_url', NULL))"
            )

            upsert_sql = production_save_order_sql()
            await connection.execute(
                upsert_sql, 1, 101, 201, "ERROR",
                json.dumps({"order_id": 1, "task": "fresh snapshot", "status": "ERROR"}),
            )
            await connection.execute(
                upsert_sql, 2, 102, 202, "INTERRUPTED",
                json.dumps({"order_id": 2, "task": "fresh snapshot", "status": "INTERRUPTED"}),
            )

            completed = await connection.fetchrow(
                "SELECT status, payload FROM grox_orders WHERE order_id = 1"
            )
            completed_payload = json.loads(completed["payload"])
            self.assertEqual(completed["status"], "COMPLETED")
            self.assertEqual(completed_payload["status"], "COMPLETED")
            self.assertEqual(completed_payload["task"], "fresh snapshot")
            self.assertTrue(completed_payload["render_recovery_manual_review"])
            self.assertEqual(
                completed_payload["render_recovery_manual_review_reason"],
                "invalid_render_identity",
            )
            self.assertEqual(
                completed_payload["render_recovery_claim_until_epoch"], 9999999999
            )

            recovered = await connection.fetchrow(
                "SELECT status, payload FROM grox_orders WHERE order_id = 2"
            )
            recovered_payload = json.loads(recovered["payload"])
            self.assertEqual(recovered["status"], "DEPLOYMENT_RECOVERED")
            self.assertEqual(recovered_payload["status"], "DEPLOYMENT_RECOVERED")
            self.assertEqual(recovered_payload["task"], "fresh snapshot")
            self.assertTrue(recovered_payload["recovered_verify_manual_review"])
            self.assertEqual(
                recovered_payload["recovered_verify_manual_review_reason"],
                "discord_thread_not_found",
            )
            self.assertEqual(
                recovered_payload["recovered_verify_claim_until_epoch"], 9999999999
            )

            # Terminal business states, immutable ownership IDs, and persisted
            # deployment identity must survive a stale snapshot with wrong IDs
            # and NULL deployment fields.
            for order_id, expected_status in (
                (3, "CANCELLED"),
                (4, "EXPIRED"),
                (5, "UNSUPPORTED"),
                (6, "ERROR"),
            ):
                await connection.execute(
                    upsert_sql,
                    order_id,
                    900 + order_id,
                    9000 + order_id,
                    "IN_PROGRESS",
                    json.dumps({
                        "order_id": order_id,
                        "discord_message_id": 900 + order_id,
                        "client_id": 9000 + order_id,
                        "status": "IN_PROGRESS",
                        "thread_id": 0,
                        "render_service_name": "",
                        "project_repo_path": "stale/repo/path",
                        "project_branch": "",
                        "project_commit_sha": "cccccccccccccccccccccccccccccccccccccccc",
                        "sandbox_request_id": "dddddddddddddddddddddddddddddddd",
                        "sandbox_run_id": 99999,
                        "sandbox_run_url": "https://github.com/owner/projects/actions/runs/99999",
                        "sandbox_status": "RUNNING",
                        "render_service_id": "srv-stale",
                        "deployment_url": "https://stale.onrender.com",
                    }),
                )

                row = await connection.fetchrow(
                    "SELECT discord_message_id, client_id, status, payload "
                    "FROM grox_orders WHERE order_id = $1",
                    order_id,
                )
                row_payload = json.loads(row["payload"])
                self.assertEqual(row["discord_message_id"], 100 + order_id)
                self.assertEqual(row["client_id"], 200 + order_id)
                self.assertEqual(row["status"], expected_status)
                self.assertEqual(row_payload["order_id"], order_id)
                self.assertEqual(row_payload["discord_message_id"], 100 + order_id)
                self.assertEqual(row_payload["client_id"], 200 + order_id)
                self.assertEqual(row_payload["status"], expected_status)
                if order_id == 4:
                    self.assertEqual(row_payload["sandbox_status"], "FAILED")

            deployment = await connection.fetchrow(
                "SELECT payload FROM grox_orders WHERE order_id = 3"
            )
            deployment_payload = json.loads(deployment["payload"])
            self.assertEqual(deployment_payload["thread_id"], 303)
            self.assertEqual(deployment_payload["render_service_name"], "grox-order-3")
            self.assertEqual(
                deployment_payload["project_repo_path"], "generated_projects/order_3"
            )
            self.assertEqual(
                deployment_payload["project_branch"], "generated-projects/order_3"
            )
            self.assertEqual(deployment_payload["project_commit_sha"], "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
            self.assertEqual(deployment_payload["sandbox_request_id"], "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")
            self.assertEqual(deployment_payload["sandbox_run_id"], 12345)
            self.assertEqual(
                deployment_payload["sandbox_run_url"],
                "https://github.com/owner/projects/actions/runs/12345",
            )
            self.assertEqual(deployment_payload["sandbox_status"], "PASSED")
            self.assertEqual(deployment_payload["render_service_id"], "srv-order-3")
            self.assertEqual(
                deployment_payload["deployment_url"], "https://order-3.onrender.com"
            )

            # When the database has no identity yet, a fresh snapshot must still
            # be able to populate the thread and Render identity for the first time.
            await connection.execute(
                upsert_sql,
                7,
                107,
                207,
                "IN_PROGRESS",
                json.dumps({
                    "order_id": 7,
                    "discord_message_id": 107,
                    "client_id": 207,
                    "status": "IN_PROGRESS",
                    "thread_id": 707,
                    "render_service_name": "grox-order-7",
                    "project_repo_path": "generated_projects/order_7",
                    "project_branch": "generated-projects/order_7",
                    "render_service_id": "srv-order-7",
                    "deployment_url": "https://order-7.onrender.com",
                }),
            )
            first_identity = await connection.fetchval(
                "SELECT payload FROM grox_orders WHERE order_id = 7"
            )
            first_identity_payload = json.loads(first_identity)
            self.assertEqual(first_identity_payload["thread_id"], 707)
            self.assertEqual(first_identity_payload["render_service_id"], "srv-order-7")
            self.assertEqual(
                first_identity_payload["deployment_url"], "https://order-7.onrender.com"
            )
        finally:
            await connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await connection.close()


if __name__ == "__main__":
    unittest.main()
