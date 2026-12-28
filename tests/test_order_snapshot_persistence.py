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
                "'recovered_verify_claim_until_epoch', 9999999999))"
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
        finally:
            await connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await connection.close()


if __name__ == "__main__":
    unittest.main()
