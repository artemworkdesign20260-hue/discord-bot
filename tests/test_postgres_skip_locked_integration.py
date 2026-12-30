"""Real PostgreSQL regression coverage for the production recovery queue SQL."""

import ast
import json
import os
from pathlib import Path
import unittest
import uuid

try:
    import asyncpg
except ImportError:  # The integration dependency is optional for local unit runs.
    asyncpg = None


def production_query(function_name, method_name):
    """Read the exact SQL literal passed to a DB method in main.py."""
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == function_name
    )
    for node in ast.walk(function):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == method_name
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            return node.args[0].value
    raise AssertionError(
        f"Could not locate production {method_name} SQL in {function_name}."
    )


def production_query_containing(function_name, method_name, marker):
    """Read a specific production SQL literal selected by a unique fragment."""
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == function_name
    )
    for node in ast.walk(function):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == method_name
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and marker in node.args[0].value
        ):
            return node.args[0].value
    raise AssertionError(
        f"Could not locate production {method_name} SQL containing {marker!r}."
    )


@unittest.skipUnless(
    asyncpg is not None and os.getenv("GROX_TEST_DATABASE_URL"),
    "requires asyncpg and GROX_TEST_DATABASE_URL",
)
class SkipLockedVisibilityIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_token_reservation_release_is_blocked_by_render_or_uncertain_state(self):
        connection = await asyncpg.connect(os.environ["GROX_TEST_DATABASE_URL"])
        schema = f"grox_token_release_render_guard_{uuid.uuid4().hex}"

        try:
            await connection.execute(f'CREATE SCHEMA "{schema}"')
            await connection.execute(f'SET search_path TO "{schema}", public')
            await connection.execute(
                "CREATE TABLE grox_orders ("
                "order_id BIGINT PRIMARY KEY, status TEXT NOT NULL, payload JSONB NOT NULL)"
            )
            await connection.execute(
                "CREATE TABLE grox_discord_token_reservations ("
                "token_fingerprint TEXT PRIMARY KEY, order_id BIGINT NOT NULL, bot_id TEXT NOT NULL UNIQUE)"
            )
            await connection.execute(
                "INSERT INTO grox_orders (order_id, status, payload) VALUES "
                "(1, 'ERROR', jsonb_build_object('error_stage', 'render_create', 'render_service_id', 'srv-1')), "
                "(2, 'ERROR', jsonb_build_object('error_stage', 'persist_render_identity')), "
                "(3, 'INTERRUPTED', jsonb_build_object('error_stage', 'render_create')), "
                "(4, 'ERROR', jsonb_build_object('error_stage', 'sandbox_self_test')), "
                "(5, 'ERROR', jsonb_build_object('error_stage', 'render_create')), "
                "(6, 'COMPLETED', jsonb_build_object('error_stage', 'render_create'))"
            )
            await connection.execute(
                "INSERT INTO grox_discord_token_reservations (token_fingerprint, order_id, bot_id) VALUES "
                "('fp1', 1, '123456789012345671'), "
                "('fp2', 2, '123456789012345672'), "
                "('fp3', 3, '123456789012345673'), "
                "('fp4', 4, '123456789012345674'), "
                "('fp5', 5, '123456789012345675'), "
                "('fp6', 6, '123456789012345676')"
            )
            release_sql = production_query("release_generated_discord_token", "execute")
            for fingerprint, order_id, expected in (
                ("fp1", 1, "DELETE 0"),
                ("fp2", 2, "DELETE 0"),
                ("fp3", 3, "DELETE 0"),
                ("fp4", 4, "DELETE 1"),
                ("fp5", 5, "DELETE 1"),
                ("fp6", 6, "DELETE 0"),
            ):
                result = await connection.execute(release_sql, fingerprint, order_id)
                self.assertEqual(result, expected, (fingerprint, order_id))
            remaining = await connection.fetch(
                "SELECT order_id FROM grox_discord_token_reservations ORDER BY order_id"
            )
            self.assertEqual([row["order_id"] for row in remaining], [1, 2, 3, 6])
        finally:
            await connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await connection.close()


    async def test_sandbox_claim_handles_malformed_and_oversized_last_checked_epochs(self):
        connection = await asyncpg.connect(os.environ["GROX_TEST_DATABASE_URL"])
        schema = f"grox_sandbox_epoch_guard_{uuid.uuid4().hex}"

        try:
            await connection.execute(f'CREATE SCHEMA "{schema}"')
            await connection.execute(f'SET search_path TO "{schema}", public')
            await connection.execute(
                "CREATE TABLE grox_orders ("
                "order_id BIGINT PRIMARY KEY, status TEXT NOT NULL, payload JSONB NOT NULL)"
            )
            await connection.execute(
                "INSERT INTO grox_orders (order_id, status, payload) VALUES "
                "(1, 'INTERRUPTED', jsonb_build_object("
                "'sandbox_status', 'UNKNOWN', "
                "'sandbox_request_id', repeat('a', 32), "
                "'project_commit_sha', repeat('b', 40), "
                "'project_repo_path', 'generated_projects/order_1', "
                "'project_branch', 'generated-projects/order_1', "
                "'sandbox_recovery_last_checked_at_epoch', repeat('9', 100))), "
                "(2, 'ERROR', jsonb_build_object("
                "'sandbox_status', 'RUNNING', "
                "'sandbox_request_id', repeat('c', 32), "
                "'project_commit_sha', repeat('d', 40), "
                "'project_repo_path', 'generated_projects/order_2', "
                "'project_branch', 'generated-projects/order_2', "
                "'sandbox_recovery_last_checked_at_epoch', 'malformed'))"
            )

            claim_sql = production_query_containing(
                "recover_interrupted_sandbox_checkpoints",
                "fetchrow",
                "sandbox_recovery_last_checked_at_epoch",
            )
            now_epoch = await connection.fetchval(
                "SELECT extract(epoch from now())::bigint"
            )
            first = await connection.fetchrow(claim_sql, now_epoch, 180)
            self.assertEqual(first["order_id"], 1)
            second = await connection.fetchrow(claim_sql, now_epoch, 180)
            self.assertEqual(second["order_id"], 2)
        finally:
            await connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await connection.close()


    async def test_sandbox_pending_probe_sees_valid_checkpoint_with_active_lease(self):
        connection = await asyncpg.connect(os.environ["GROX_TEST_DATABASE_URL"])
        schema = f"grox_sandbox_pending_{uuid.uuid4().hex}"

        try:
            await connection.execute(f'CREATE SCHEMA "{schema}"')
            await connection.execute(f'SET search_path TO "{schema}", public')
            await connection.execute(
                "CREATE TABLE grox_orders ("
                "order_id BIGINT PRIMARY KEY, status TEXT NOT NULL, "
                "payload JSONB NOT NULL, updated_at TIMESTAMPTZ)"
            )
            await connection.execute(
                "INSERT INTO grox_orders (order_id, status, payload) VALUES "
                "(1, 'INTERRUPTED', jsonb_build_object("
                "'sandbox_status', 'UNKNOWN', "
                "'sandbox_request_id', repeat('a', 32), "
                "'project_commit_sha', repeat('b', 40), "
                "'project_repo_path', 'generated_projects/order_1', "
                "'project_branch', 'generated-projects/order_1', "
                "'sandbox_recovery_claim_until_epoch', (extract(epoch from now())::bigint + 180)::text)), "
                "(2, 'INTERRUPTED', jsonb_build_object("
                "'sandbox_status', 'UNKNOWN', "
                "'sandbox_request_id', repeat('c', 32), "
                "'project_commit_sha', repeat('d', 40), "
                "'project_repo_path', 'generated_projects/order_2', "
                "'project_branch', 'generated-projects/order_2', "
                "'sandbox_recovery_manual_review', TRUE))"
            )

            pending_sql = production_query_containing(
                "recover_interrupted_sandbox_checkpoints",
                "fetchval",
                "SELECT EXISTS",
            )
            self.assertTrue(await connection.fetchval(pending_sql))

            await connection.execute(
                "UPDATE grox_orders SET payload = jsonb_set("
                "payload, '{sandbox_recovery_manual_review}', 'true'::jsonb) "
                "WHERE order_id = 1"
            )
            self.assertFalse(await connection.fetchval(pending_sql))
        finally:
            await connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await connection.close()

    async def test_malformed_interrupted_render_orders_are_quarantined(self):
        connection = await asyncpg.connect(os.environ["GROX_TEST_DATABASE_URL"])
        schema = f"grox_interrupted_quarantine_{uuid.uuid4().hex}"

        try:
            await connection.execute(f'CREATE SCHEMA "{schema}"')
            await connection.execute(f'SET search_path TO "{schema}", public')
            await connection.execute(
                "CREATE TABLE grox_orders ("
                "order_id BIGINT PRIMARY KEY, status TEXT NOT NULL, "
                "payload JSONB NOT NULL, updated_at TIMESTAMPTZ)"
            )
            await connection.execute(
                "INSERT INTO grox_orders (order_id, status, payload) VALUES "
                "(1, 'INTERRUPTED', '[]'::jsonb), "
                "(2, 'INTERRUPTED', jsonb_build_object('render_service_name', 'grox-order-2')), "
                "(3, 'INTERRUPTED', jsonb_build_object("
                "'render_service_name', 'grox-order-3', "
                "'project_repo_path', 'generated_projects/order_3', "
                "'project_branch', 'generated-projects/order_3')), "
                "(4, 'INTERRUPTED', '{}'::jsonb), "
                "(5, 'INTERRUPTED', jsonb_build_object('render_service_id', 'srv-orphaned')), "
                "(6, 'INTERRUPTED', jsonb_build_object("
                "'sandbox_status', 'UNKNOWN', "
                "'sandbox_request_id', repeat('a', 32), "
                "'project_commit_sha', repeat('b', 40), "
                "'project_repo_path', 'generated_projects/order_6', "
                "'project_branch', 'generated-projects/order_6')), "
                "(7, 'ERROR', jsonb_build_object("
                "'error_stage', 'persist_render_identity', "
                "'project_repo_path', 'generated_projects/order_7', "
                "'project_branch', 'generated-projects/order_7'))"
            )

            quarantine_sql = production_query(
                "mark_invalid_interrupted_render_orders_for_manual_review", "fetch"
            )
            first_batch = await connection.fetch(quarantine_sql, 1)
            self.assertEqual([row["order_id"] for row in first_batch], [1])
            self.assertEqual(first_batch[0]["review_reason"], "payload_not_object")
            preserved = await connection.fetchval(
                "SELECT payload->'render_recovery_original_payload' = '[]'::jsonb "
                "AND payload->>'render_recovery_manual_review' = 'true' "
                "AND status = 'INTERRUPTED' "
                "FROM grox_orders WHERE order_id = 1"
            )
            self.assertTrue(preserved)

            second_batch = await connection.fetch(quarantine_sql, 1)
            self.assertEqual([row["order_id"] for row in second_batch], [2])
            self.assertEqual(second_batch[0]["review_reason"], "invalid_render_identity")
            partial = await connection.fetchval(
                "SELECT payload->>'render_recovery_manual_review' = 'true' "
                "AND payload->>'render_recovery_manual_review_reason' = 'invalid_render_identity' "
                "FROM grox_orders WHERE order_id = 2"
            )
            self.assertTrue(partial)
            third_batch = await connection.fetch(quarantine_sql, 1)
            self.assertEqual([row["order_id"] for row in third_batch], [4])
            self.assertEqual(third_batch[0]["review_reason"], "interrupted_before_render_identity")
            self.assertEqual(third_batch[0]["order_id"], 4)
            no_render_identity = await connection.fetchval(
                "SELECT payload->>'render_recovery_manual_review' = 'true' "
                "AND payload->>'render_recovery_manual_review_reason' = 'interrupted_before_render_identity' "
                "FROM grox_orders WHERE order_id = 4"
            )
            self.assertTrue(no_render_identity)
            fourth_batch = await connection.fetch(quarantine_sql, 1)
            self.assertEqual([row["order_id"] for row in fourth_batch], [5])
            self.assertEqual(fourth_batch[0]["review_reason"], "invalid_render_identity")
            fifth_batch = await connection.fetch(quarantine_sql, 1)
            self.assertEqual([row["order_id"] for row in fifth_batch], [7])
            self.assertEqual(
                fifth_batch[0]["review_reason"],
                "render_identity_persistence_incomplete",
            )
            error_identity_reviewed = await connection.fetchval(
                "SELECT status = 'ERROR' "
                "AND payload->>'render_recovery_manual_review' = 'true' "
                "AND payload->>'render_recovery_manual_review_reason' = 'render_identity_persistence_incomplete' "
                "FROM grox_orders WHERE order_id = 7"
            )
            self.assertTrue(error_identity_reviewed)
            self.assertEqual(await connection.fetch(quarantine_sql, 1), [])
            sandbox_checkpoint = await connection.fetchval(
                "SELECT status = 'INTERRUPTED' "
                "AND payload->>'sandbox_status' = 'UNKNOWN' "
                "AND payload->>'render_recovery_manual_review' IS NULL "
                "FROM grox_orders WHERE order_id = 6"
            )
            self.assertTrue(sandbox_checkpoint)
            orphaned_id = await connection.fetchval(
                "SELECT payload->>'render_recovery_manual_review' = 'true' "
                "AND payload->>'render_recovery_manual_review_reason' = 'invalid_render_identity' "
                "FROM grox_orders WHERE order_id = 5"
            )
            self.assertTrue(orphaned_id)

            pending_sql = production_query_containing(
                "recover_unlinked_render_services",
                "fetchval",
                "Keep retrying while any eligible recovery row remains.",
            )
            self.assertTrue(await connection.fetchval(pending_sql))
            await connection.execute("DELETE FROM grox_orders WHERE order_id = 3")
            self.assertFalse(await connection.fetchval(pending_sql))
        finally:
            await connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await connection.close()


    async def test_render_identity_persistence_errors_are_claimed_but_other_errors_are_not(self):
        connection = await asyncpg.connect(os.environ["GROX_TEST_DATABASE_URL"])
        schema = f"grox_render_identity_error_recovery_{uuid.uuid4().hex}"

        try:
            await connection.execute(f'CREATE SCHEMA "{schema}"')
            await connection.execute(f'SET search_path TO "{schema}", public')
            await connection.execute(
                "CREATE TABLE grox_orders ("
                "order_id BIGINT PRIMARY KEY, status TEXT NOT NULL, "
                "payload JSONB NOT NULL, updated_at TIMESTAMPTZ)"
            )
            await connection.execute(
                "INSERT INTO grox_orders (order_id, status, payload) VALUES "
                "(1, 'ERROR', jsonb_build_object("
                "'error_stage', 'persist_render_identity', "
                "'render_service_name', 'grox-order-1-abcdef', "
                "'project_repo_path', 'generated_projects/order_1_abcdef', "
                "'project_branch', 'generated-projects/order_1_abcdef')), "
                "(2, 'ERROR', jsonb_build_object("
                "'error_stage', 'render_create', "
                "'render_service_name', 'grox-order-2-abcdef', "
                "'project_repo_path', 'generated_projects/order_2_abcdef', "
                "'project_branch', 'generated-projects/order_2_abcdef')), "
                "(3, 'INTERRUPTED', jsonb_build_object("
                "'render_service_name', 'grox-order-3-abcdef', "
                "'project_repo_path', 'generated_projects/order_3_abcdef', "
                "'project_branch', 'generated-projects/order_3_abcdef'))"
            )
            claim_sql = production_query(
                "recover_unlinked_render_services", "fetch"
            )
            rows = await connection.fetch(claim_sql, 10, 20)
            claimed_ids = {row["order_id"] for row in rows}
            self.assertEqual(claimed_ids, {1, 3})
            error_claim = await connection.fetchrow(
                "SELECT status, payload->>'render_recovery_claim_until_epoch' AS claim "
                "FROM grox_orders WHERE order_id = 1"
            )
            self.assertEqual(error_claim["status"], "ERROR")
            self.assertTrue(error_claim["claim"])
            self.assertIsNone(await connection.fetchval(
                "SELECT payload->>'render_recovery_claim_until_epoch' "
                "FROM grox_orders WHERE order_id = 2"
            ))
        finally:
            await connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await connection.close()


    async def test_sandbox_pending_probe_executes_and_sees_leased_checkpoint(self):
        connection = await asyncpg.connect(os.environ["GROX_TEST_DATABASE_URL"])
        schema = f"grox_sandbox_pending_{uuid.uuid4().hex}"

        try:
            await connection.execute(f'CREATE SCHEMA "{schema}"')
            await connection.execute(f'SET search_path TO "{schema}", public')
            await connection.execute(
                "CREATE TABLE grox_orders ("
                "order_id BIGINT PRIMARY KEY, status TEXT NOT NULL, payload JSONB NOT NULL)"
            )
            await connection.execute(
                "INSERT INTO grox_orders (order_id, status, payload) VALUES "
                "(1, 'INTERRUPTED', jsonb_build_object("
                "'sandbox_status', 'UNKNOWN', "
                "'sandbox_request_id', repeat('a', 32), "
                "'project_commit_sha', repeat('b', 40), "
                "'project_repo_path', 'generated_projects/order_1', "
                "'project_branch', 'generated-projects/order_1', "
                "'sandbox_recovery_claim_until_epoch', 9999999999)), "
                "(2, 'ERROR', jsonb_build_object("
                "'sandbox_status', 'RUNNING', "
                "'sandbox_request_id', 'not-a-valid-request-id', "
                "'project_commit_sha', repeat('c', 40), "
                "'project_repo_path', 'generated_projects/order_2', "
                "'project_branch', 'generated-projects/order_2'))"
            )

            pending_sql = production_query(
                "recover_interrupted_sandbox_checkpoints", "fetchval"
            )
            claim_sql = production_query(
                "recover_interrupted_sandbox_checkpoints", "fetchrow"
            )

            # The probe intentionally sees a valid checkpoint even while a
            # different worker owns its lease; the claim query must skip it.
            self.assertTrue(await connection.fetchval(pending_sql))
            self.assertIsNone(await connection.fetchrow(claim_sql, 1, 180))

            await connection.execute(
                "UPDATE grox_orders SET payload = payload - 'sandbox_recovery_claim_until_epoch' "
                "WHERE order_id = 1"
            )
            claimed = await connection.fetchrow(claim_sql, 1, 180)
            self.assertEqual(claimed["order_id"], 1)
            self.assertTrue(await connection.fetchval(pending_sql))

            await connection.execute(
                "UPDATE grox_orders SET payload = payload || "
                "jsonb_build_object('sandbox_recovery_manual_review', TRUE) "
                "WHERE order_id = 1"
            )
            self.assertFalse(await connection.fetchval(pending_sql))
        finally:
            await connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await connection.close()


    async def test_uncommitted_skip_locked_claim_remains_visible_to_pending_check(self):
        connection_url = os.environ["GROX_TEST_DATABASE_URL"]
        first = await asyncpg.connect(connection_url)
        second = await asyncpg.connect(connection_url)
        schema = f"grox_skip_locked_probe_{uuid.uuid4().hex}"

        try:
            await first.execute(f'CREATE SCHEMA "{schema}"')
            for connection in (first, second):
                await connection.execute(f'SET search_path TO "{schema}", public')
            await first.execute(
                "CREATE TABLE grox_orders ("
                "order_id BIGINT PRIMARY KEY, status TEXT NOT NULL, "
                "payload JSONB NOT NULL, updated_at TIMESTAMPTZ)"
            )
            await first.execute(
                "INSERT INTO grox_orders (order_id, status, payload) "
                "VALUES (1, 'INTERRUPTED', "
                "jsonb_build_object('render_service_name', 'grox-order-1', "
                "'project_repo_path', 'generated_projects/order_1', "
                "'project_branch', 'generated-projects/order_1'))"
            )

            claim_sql = production_query("recover_unlinked_render_services", "fetch")
            pending_sql = production_query_containing(
                "recover_unlinked_render_services",
                "fetchval",
                "Keep retrying while any eligible recovery row remains.",
            )

            await first.execute("BEGIN")
            claimed = await first.fetch(claim_sql, 1, 20)
            self.assertEqual(len(claimed), 1)
            self.assertEqual(claimed[0]["order_id"], 1)

            skipped = await second.fetch(claim_sql, 1, 20)
            self.assertEqual(skipped, [])

            # The uncommitted claim is invisible to the second connection's MVCC
            # snapshot, but the exact production pending-work probe must still see it.
            pending = await second.fetchval(pending_sql)
            self.assertTrue(pending)

            await first.execute("ROLLBACK")
            retried = await second.fetch(claim_sql, 1, 20)
            self.assertEqual(len(retried), 1)
            self.assertEqual(retried[0]["order_id"], 1)
        finally:
            if first.is_in_transaction():
                await first.execute("ROLLBACK")
            await first.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await first.close()
            await second.close()


    async def test_recovery_claim_rotation_does_not_revisit_the_oldest_order(self):
        connection = await asyncpg.connect(os.environ["GROX_TEST_DATABASE_URL"])
        schema = f"grox_recovery_fairness_{uuid.uuid4().hex}"

        try:
            await connection.execute(f'CREATE SCHEMA "{schema}"')
            await connection.execute(f'SET search_path TO "{schema}", public')
            await connection.execute(
                "CREATE TABLE grox_orders ("
                "order_id BIGINT PRIMARY KEY, status TEXT NOT NULL, "
                "payload JSONB NOT NULL, updated_at TIMESTAMPTZ)"
            )
            await connection.execute(
                "INSERT INTO grox_orders (order_id, status, payload, updated_at) VALUES "
                "(1, 'INTERRUPTED', jsonb_build_object("
                "'render_service_name', 'grox-order-1', "
                "'project_repo_path', 'generated_projects/order_1', "
                "'project_branch', 'generated-projects/order_1', "
                "'render_recovery_last_checked_at_epoch', 100), "
                "TIMESTAMPTZ '2020-01-01 00:00:00+00'), "
                "(2, 'INTERRUPTED', jsonb_build_object("
                "'render_service_name', 'grox-order-2', "
                "'project_repo_path', 'generated_projects/order_2', "
                "'project_branch', 'generated-projects/order_2', "
                "'render_recovery_last_checked_at_epoch', 200), "
                "TIMESTAMPTZ '2020-01-02 00:00:00+00')"
            )

            claim_sql = production_query("recover_unlinked_render_services", "fetch")
            release_sql = production_query_containing(
                "recover_unlinked_render_services",
                "execute",
                "payload = payload - 'render_recovery_claim_until_epoch'",
            )

            first_claim = await connection.fetch(claim_sql, 1, 20)
            self.assertEqual([row["order_id"] for row in first_claim], [1])
            self.assertIn("render_recovery_last_checked_at_epoch", first_claim[0]["payload"])
            first_updated_at = await connection.fetchval(
                "SELECT updated_at FROM grox_orders WHERE order_id = 1"
            )
            self.assertEqual(first_updated_at.isoformat(), "2020-01-01T00:00:00+00:00")

            await connection.execute(
                release_sql,
                first_claim[0]["order_id"],
                first_claim[0]["claim_until_epoch"],
            )

            first_updated_at_after_release = await connection.fetchval(
                "SELECT updated_at FROM grox_orders WHERE order_id = 1"
            )
            self.assertEqual(first_updated_at_after_release, first_updated_at)

            second_claim = await connection.fetch(claim_sql, 1, 20)
            self.assertEqual([row["order_id"] for row in second_claim], [2])
        finally:
            await connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await connection.close()

    async def test_recovery_claim_and_pending_probe_exclude_manual_review_and_bad_identity(self):
        connection = await asyncpg.connect(os.environ["GROX_TEST_DATABASE_URL"])
        schema = f"grox_recovery_filter_{uuid.uuid4().hex}"

        try:
            await connection.execute(f'CREATE SCHEMA "{schema}"')
            await connection.execute(f'SET search_path TO "{schema}", public')
            await connection.execute(
                "CREATE TABLE grox_orders ("
                "order_id BIGINT PRIMARY KEY, status TEXT NOT NULL, "
                "payload JSONB NOT NULL, updated_at TIMESTAMPTZ)"
            )
            await connection.execute(
                "INSERT INTO grox_orders (order_id, status, payload) VALUES "
                "(1, 'INTERRUPTED', jsonb_build_object("
                "'render_service_name', 'grox-order-1', "
                "'project_repo_path', 'generated_projects/order_1', "
                "'project_branch', 'generated-projects/order_1')), "
                "(2, 'INTERRUPTED', jsonb_build_object("
                "'render_service_name', 'grox-order-2', "
                "'project_repo_path', 'generated_projects/order_2', "
                "'project_branch', 'generated-projects/order_2', "
                "'render_recovery_manual_review', TRUE)), "
                "(3, 'INTERRUPTED', jsonb_build_object("
                "'render_service_name', 123, "
                "'project_repo_path', 'generated_projects/order_3', "
                "'project_branch', 'generated-projects/order_3')), "
                "(4, 'INTERRUPTED', jsonb_build_object("
                "'render_service_name', ' grox-order-4 ', "
                "'project_repo_path', 'generated_projects/order_4', "
                "'project_branch', 'generated-projects/order_4'))"
            )

            claim_sql = production_query("recover_unlinked_render_services", "fetch")
            pending_sql = production_query_containing(
                "recover_unlinked_render_services",
                "fetchval",
                "Keep retrying while any eligible recovery row remains.",
            )

            claimed = await connection.fetch(claim_sql, 1, 20)
            self.assertEqual([row["order_id"] for row in claimed], [1])
            self.assertTrue(await connection.fetchval(pending_sql))

            await connection.execute(
                "UPDATE grox_orders SET payload = payload || "
                "jsonb_build_object('render_recovery_manual_review', TRUE) "
                "WHERE order_id = 1"
            )
            self.assertTrue(await connection.fetchval(pending_sql))
            malformed_claim = await connection.fetch(claim_sql, 1, 20)
            self.assertEqual([row["order_id"] for row in malformed_claim], [4])
            await connection.execute(
                "UPDATE grox_orders SET payload = payload || "
                "jsonb_build_object('render_recovery_manual_review', TRUE) "
                "WHERE order_id = 4"
            )
            self.assertFalse(await connection.fetchval(pending_sql))
        finally:
            await connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await connection.close()

    async def test_verification_candidate_query_claims_only_structurally_valid_orders(self):
        connection = await asyncpg.connect(os.environ["GROX_TEST_DATABASE_URL"])
        schema = f"grox_verify_candidates_{uuid.uuid4().hex}"

        try:
            await connection.execute(f'CREATE SCHEMA "{schema}"')
            await connection.execute(f'SET search_path TO "{schema}", public')
            await connection.execute(
                "CREATE TABLE grox_orders ("
                "order_id BIGINT PRIMARY KEY, discord_message_id BIGINT, "
                "client_id BIGINT, status TEXT NOT NULL, payload JSONB NOT NULL)"
            )
            await connection.execute(
                "CREATE TABLE grox_discord_token_reservations ("
                "order_id BIGINT NOT NULL, bot_id TEXT)"
            )
            await connection.execute(
                "INSERT INTO grox_orders "
                "(order_id, discord_message_id, client_id, status, payload) VALUES "
                "(1, 11, 21, 'DEPLOYMENT_RECOVERED', jsonb_build_object("
                "'order_id', 1, 'discord_message_id', 11, 'client_id', 21, "
                "'client_name', 'no reservation', 'thread_id', '31', "
                "'render_service_id', 'srv_no_reservation', "
                "'deployment_url', 'https://no-reservation.onrender.com')), "
                "(2, 12, 22, 'DEPLOYMENT_RECOVERED', jsonb_build_object("
                "'order_id', 2, 'discord_message_id', 12, 'client_id', 22, "
                "'client_name', 'valid', 'thread_id', '32', "
                "'render_service_id', 'srv_valid', "
                "'deployment_url', 'https://valid.onrender.com')), "
                "(3, 13, 23, 'DEPLOYMENT_RECOVERED', jsonb_build_object("
                "'order_id', 3, 'discord_message_id', 13, 'client_id', 23, "
                "'client_name', 'multiple', 'thread_id', '33', "
                "'render_service_id', 'srv_multiple', "
                "'deployment_url', 'https://multiple.onrender.com')), "
                "(4, 14, 24, 'DEPLOYMENT_RECOVERED', jsonb_build_object("
                "'order_id', 4, 'discord_message_id', 14, 'client_id', 24, "
                "'client_name', 'bad bot id', 'thread_id', '34', "
                "'render_service_id', 'srv_bad_bot', "
                "'deployment_url', 'https://bad-bot.onrender.com')), "
                "(5, 15, 25, 'DEPLOYMENT_RECOVERED', jsonb_build_object("
                "'order_id', 999, 'discord_message_id', 15, 'client_id', 25, "
                "'client_name', 'mismatch', 'thread_id', '35', "
                "'render_service_id', 'srv_mismatch', "
                "'deployment_url', 'https://mismatch.onrender.com')), "
                "(6, 16, 26, 'DEPLOYMENT_RECOVERED', jsonb_build_object("
                "'order_id', 6, 'discord_message_id', 16, 'client_id', 26, "
                "'client_name', 'numeric service ID', 'thread_id', '36', "
                "'render_service_id', 123, "
                "'deployment_url', 'https://numeric-service.onrender.com')), "
                "(7, 17, 27, 'DEPLOYMENT_RECOVERED', '[]'::jsonb), "
                "(8, 18, 28, 'DEPLOYMENT_RECOVERED', jsonb_build_object("
                "'order_id', 8, 'discord_message_id', 18, 'client_id', 28, "
                "'client_name', 'padded service ID', 'thread_id', '38', "
                "'render_service_id', ' srv_padded ', "
                "'deployment_url', 'https://padded.onrender.com')), "
                "(9, 19, 29, 'DEPLOYMENT_RECOVERED', jsonb_build_object("
                "'order_id', 9, 'discord_message_id', 19, 'client_id', 29, "
                "'client_name', '   ', 'thread_id', '39', "
                "'render_service_id', 'srv_blank_name', "
                "'deployment_url', 'https://blank-name.onrender.com')), "
                "(10, 20, 30, 'DEPLOYMENT_RECOVERED', jsonb_build_object("
                "'order_id', 10, 'discord_message_id', 20, 'client_id', 30, "
                "'client_name', 'short reserved bot ID', 'thread_id', '40', "
                "'render_service_id', 'srv_short_bot_id', "
                "'deployment_url', 'https://short-bot-id.onrender.com'))"
            )
            await connection.execute(
                "INSERT INTO grox_discord_token_reservations (order_id, bot_id) VALUES "
                "(2, '12345678901234567'), (3, '12345678901234568'), (3, '12345678901234569'), (4, 'not-numeric'), "
                "(5, '12345678901234570'), (6, '12345678901234571'), "
                "(8, '12345678901234572'), (9, '12345678901234573'), "
                "(10, '1234567890123456')"
            )

            quarantine_sql = production_query(
                "mark_invalid_recovered_render_orders_for_manual_review", "fetch"
            )
            quarantined = await connection.fetch(quarantine_sql)
            self.assertEqual(
                {row["order_id"] for row in quarantined},
                {1, 3, 4, 5, 6, 7, 8, 9, 10},
            )
            self.assertEqual(
                {row["review_reason"] for row in quarantined},
                {
                    "reservation_count_not_one",
                    "invalid_reserved_bot_id",
                    "payload_identity_mismatch",
                    "invalid_render_service_id",
                    "payload_not_object",
                    "invalid_render_service_id",
                    "invalid_client_name",
                    "invalid_reserved_bot_id",
                },
            )

            claim_sql = production_query("verify_recovered_render_orders", "fetch")
            claimed = await connection.fetch(claim_sql, 0, 1, 20)

            self.assertEqual([row["order_id"] for row in claimed], [2])
            self.assertEqual(claimed[0]["reservation_count"], 1)
            self.assertEqual(claimed[0]["bot_id"], "12345678901234567")
            untouched = await connection.fetch(
                "SELECT order_id, payload ? 'recovered_verify_claim_until_epoch' AS claimed, "
                "payload->>'recovered_verify_manual_review' AS manual_review "
                "FROM grox_orders WHERE order_id <> 2 ORDER BY order_id"
            )
            self.assertEqual([row["order_id"] for row in untouched], [1, 3, 4, 5, 6, 7, 8, 9, 10])
            self.assertTrue(all(not row["claimed"] for row in untouched))
            self.assertTrue(all(row["manual_review"] == "true" for row in untouched))
            original_payload_preserved = await connection.fetchval(
                "SELECT payload->'recovered_verify_original_payload' = '[]'::jsonb "
                "FROM grox_orders WHERE order_id = 7"
            )
            self.assertTrue(original_payload_preserved)

            # The claim query must independently reject whitespace-only names,
            # even if a concurrent writer clears the quarantine marker.
            await connection.execute(
                "UPDATE grox_orders SET payload = payload - 'recovered_verify_manual_review' "
                "WHERE order_id = 9"
            )
            whitespace_name_claim = await connection.fetch(claim_sql, 8, 1, 20)
            self.assertEqual(whitespace_name_claim, [])

            manual_review_sql = production_query(
                "mark_recovered_order_for_manual_review", "execute"
            )
            await connection.execute(
                manual_review_sql, 2, "discord_thread_not_found", claimed[0]["claim_until_epoch"]
            )
            manual_review = await connection.fetchrow(
                "SELECT status, payload->>'recovered_verify_manual_review' AS marker, "
                "payload->>'recovered_verify_manual_review_reason' AS reason "
                "FROM grox_orders WHERE order_id = 2"
            )
            self.assertEqual(manual_review["status"], "DEPLOYMENT_RECOVERED")
            self.assertEqual(manual_review["marker"], "true")
            self.assertEqual(manual_review["reason"], "discord_thread_not_found")
            reservation_count = await connection.fetchval(
                "SELECT COUNT(*) FROM grox_discord_token_reservations WHERE order_id = 2"
            )
            self.assertEqual(reservation_count, 1)
        finally:
            await connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await connection.close()

    async def test_verification_pending_probe_excludes_ineligible_reservation_rows(self):
        connection = await asyncpg.connect(os.environ["GROX_TEST_DATABASE_URL"])
        schema = f"grox_verify_probe_{uuid.uuid4().hex}"

        try:
            await connection.execute(f'CREATE SCHEMA "{schema}"')
            await connection.execute(f'SET search_path TO "{schema}", public')
            await connection.execute(
                "CREATE TABLE grox_orders ("
                "order_id BIGINT PRIMARY KEY, discord_message_id BIGINT, "
                "client_id BIGINT, status TEXT NOT NULL, payload JSONB NOT NULL)"
            )
            await connection.execute(
                "CREATE TABLE grox_discord_token_reservations ("
                "order_id BIGINT NOT NULL, bot_id TEXT)"
            )
            await connection.execute(
                "INSERT INTO grox_orders "
                "(order_id, discord_message_id, client_id, status, payload) VALUES "
                "(1, 10, 20, 'DEPLOYMENT_RECOVERED', '{}'::jsonb), "
                "(2, 20, 30, 'DEPLOYMENT_RECOVERED', "
                "jsonb_build_object('order_id', 2, 'discord_message_id', 20, "
                "'client_id', 30, 'client_name', 'valid', 'thread_id', '40', "
                "'render_service_id', 'srv_valid', "
                "'deployment_url', 'https://valid.onrender.com')), "
                "(3, 30, 40, 'DEPLOYMENT_RECOVERED', "
                "jsonb_build_object('order_id', 3, 'discord_message_id', 30, "
                "'client_id', 40, 'client_name', 'no reservation', 'thread_id', '50', "
                "'render_service_id', 'srv_none', "
                "'deployment_url', 'https://none.onrender.com')), "
                "(4, 40, 50, 'DEPLOYMENT_RECOVERED', "
                "jsonb_build_object('order_id', 4, 'discord_message_id', 40, "
                "'client_id', 50, 'client_name', 'multiple reservations', 'thread_id', '60', "
                "'render_service_id', 'srv_multiple', "
                "'deployment_url', 'https://multiple.onrender.com')), "
                "(5, 50, 60, 'DEPLOYMENT_RECOVERED', "
                "jsonb_build_object('order_id', 5, 'discord_message_id', 50, "
                "'client_id', 60, 'client_name', 'invalid bot id', 'thread_id', '70', "
                "'render_service_id', 'srv_invalid', "
                "'deployment_url', 'https://invalid.onrender.com'))"
            )
            await connection.execute(
                "INSERT INTO grox_discord_token_reservations (order_id, bot_id) "
                "VALUES (2, '12345678901234567'), (4, '12345678901234568'), "
                "(4, '12345678901234569'), (5, 'not-numeric')"
            )

            quarantine_sql = production_query(
                "mark_invalid_recovered_render_orders_for_manual_review", "fetch"
            )
            await connection.fetch(quarantine_sql)
            pending_sql = production_query("verify_recovered_render_orders", "fetchval")
            self.assertTrue(await connection.fetchval(pending_sql))

            await connection.execute(
                "UPDATE grox_orders SET payload = jsonb_set("
                "payload, '{order_id}', to_jsonb(999), true) WHERE order_id = 2"
            )
            # Once the valid row becomes malformed, quarantine it before the
            # pending-work probe decides whether another retry is necessary.
            await connection.fetch(quarantine_sql)
            self.assertFalse(await connection.fetchval(pending_sql))

            await connection.execute("DELETE FROM grox_orders WHERE order_id = 2")
            # Malformed records are durably quarantined and must not keep retries alive.
            self.assertFalse(await connection.fetchval(pending_sql))
        finally:
            await connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await connection.close()



    async def test_uncommitted_manual_review_quarantine_remains_visible_to_pending_probe(self):
        connection_url = os.environ["GROX_TEST_DATABASE_URL"]
        first = await asyncpg.connect(connection_url)
        second = await asyncpg.connect(connection_url)
        schema = f"grox_verify_quarantine_lock_{uuid.uuid4().hex}"

        try:
            await first.execute(f'CREATE SCHEMA "{schema}"')
            for connection in (first, second):
                await connection.execute(f'SET search_path TO "{schema}", public')
            await first.execute(
                "CREATE TABLE grox_orders ("
                "order_id BIGINT PRIMARY KEY, discord_message_id BIGINT, "
                "client_id BIGINT, status TEXT NOT NULL, payload JSONB NOT NULL)"
            )
            await first.execute(
                "CREATE TABLE grox_discord_token_reservations ("
                "order_id BIGINT NOT NULL, bot_id TEXT)"
            )
            await first.execute(
                "INSERT INTO grox_orders "
                "(order_id, discord_message_id, client_id, status, payload) "
                "VALUES (1, 10, 20, 'DEPLOYMENT_RECOVERED', '{}'::jsonb)"
            )

            quarantine_sql = production_query(
                "mark_invalid_recovered_render_orders_for_manual_review", "fetch"
            )
            pending_sql = production_query("verify_recovered_render_orders", "fetchval")

            await first.execute("BEGIN")
            first_marked = await first.fetch(quarantine_sql)
            self.assertEqual([row["order_id"] for row in first_marked], [1])

            second_marked = await second.fetch(quarantine_sql)
            self.assertEqual(second_marked, [])
            # The first transaction's manual-review marker is uncommitted, so
            # the pending probe must still see the malformed row and request a retry.
            self.assertTrue(await second.fetchval(pending_sql))

            await first.execute("ROLLBACK")
            retried = await second.fetch(quarantine_sql)
            self.assertEqual([row["order_id"] for row in retried], [1])
            self.assertFalse(await second.fetchval(pending_sql))
        finally:
            if first.is_in_transaction():
                await first.execute("ROLLBACK")
            await first.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await first.close()
            await second.close()


    async def test_github_publication_recovery_claims_only_valid_rows_and_skips_locked(self):
        connection_url = os.environ["GROX_TEST_DATABASE_URL"]
        first = await asyncpg.connect(connection_url)
        second = await asyncpg.connect(connection_url)
        schema = f"grox_github_publication_recovery_{uuid.uuid4().hex}"

        try:
            await first.execute(f'CREATE SCHEMA "{schema}"')
            for connection in (first, second):
                await connection.execute(f'SET search_path TO "{schema}", public')
            await first.execute(
                "CREATE TABLE grox_orders ("
                "order_id BIGINT PRIMARY KEY, status TEXT NOT NULL, "
                "payload JSONB NOT NULL, updated_at TIMESTAMPTZ)"
            )
            await first.execute(
                "INSERT INTO grox_orders (order_id, status, payload) VALUES "
                "(1, 'INTERRUPTED', jsonb_build_object("
                "'error_stage', 'github_publish', "
                "'project_repo_path', 'generated_projects/order_1', "
                "'project_branch', 'generated-projects/order_1', "
                "'project_commit_sha', repeat('a', 40))), "
                "(2, 'ERROR', jsonb_build_object("
                "'error_stage', 'github_publish', "
                "'project_repo_path', 'generated_projects/order_2', "
                "'project_branch', 'generated-projects/order_2', "
                "'project_commit_sha', repeat('b', 40))), "
                "(3, 'INTERRUPTED', jsonb_build_object("
                "'error_stage', 'github_publish', "
                "'project_repo_path', 'generated_projects/order_3', "
                "'project_branch', 'generated-projects/order_3', "
                "'project_commit_sha', repeat('c', 40), "
                "'github_publication_verification_claim_until_epoch', "
                "(extract(epoch from now())::bigint + 180)::text)), "
                "(4, 'INTERRUPTED', jsonb_build_object("
                "'error_stage', 'github_publish', "
                "'project_repo_path', ' generated_projects/order_4 ', "
                "'project_branch', 'generated-projects/order_4', "
                "'project_commit_sha', repeat('d', 40))), "
                "(5, 'INTERRUPTED', jsonb_build_object("
                "'error_stage', 'github_publish', "
                "'project_repo_path', 'generated_projects/order_5', "
                "'project_branch', ' generated-projects/order_5 ', "
                "'project_commit_sha', repeat('e', 40))), "
                "(6, 'INTERRUPTED', jsonb_build_object("
                "'error_stage', 'github_publish', "
                "'project_repo_path', 'generated_projects/order_6', "
                "'project_branch', 'generated-projects/order_6', "
                "'project_commit_sha', repeat('z', 40))), "
                "(7, 'INTERRUPTED', jsonb_build_object("
                "'error_stage', 'render_deploy', "
                "'project_repo_path', 'generated_projects/order_7', "
                "'project_branch', 'generated-projects/order_7', "
                "'project_commit_sha', repeat('f', 40))), "
                "(8, 'COMPLETED', jsonb_build_object("
                "'error_stage', 'github_publish', "
                "'project_repo_path', 'generated_projects/order_8', "
                "'project_branch', 'generated-projects/order_8', "
                "'project_commit_sha', repeat('1', 40))), "
                "(9, 'INTERRUPTED', jsonb_build_object("
                "'error_stage', 'github_publish', "
                "'project_repo_path', 'generated_projects/order_9', "
                "'project_branch', 'generated-projects/order_9', "
                "'project_commit_sha', repeat('9', 40), "
                "'github_publication_verification_claim_until_epoch', repeat('9', 100))), "
                "(10, 'INTERRUPTED', jsonb_build_object("
                "'error_stage', 'github_publish', "
                "'project_repo_path', 'generated_projects/order_10', "
                "'project_branch', 'generated-projects/order_10', "
                "'project_commit_sha', repeat('a', 40), "
                "'github_publication_verification_claim_until_epoch', 'malformed'))"
            )

            claim_sql = production_query(
                "recover_uncertain_github_publications", "fetchrow"
            )
            pending_sql = production_query_containing(
                "recover_uncertain_github_publications",
                "fetchval",
                "SELECT EXISTS",
            )
            now_epoch = await first.fetchval(
                "SELECT extract(epoch from now())::bigint"
            )

            self.assertTrue(await second.fetchval(pending_sql))

            # Keep the first claim uncommitted. A second worker must skip its
            # row-lock and claim the next valid order, not duplicate the claim.
            await first.execute("BEGIN")
            first_claim = await first.fetchrow(claim_sql, now_epoch, 180)
            self.assertEqual(first_claim["order_id"], 1)
            second_claim = await second.fetchrow(claim_sql, now_epoch, 180)
            self.assertEqual(second_claim["order_id"], 2)

            # An oversized numeric lease and malformed lease are treated as
            # expired instead of causing bigint overflow or blocking the worker.
            self.assertTrue(await second.fetchval(pending_sql))
            oversized = await second.fetchrow(claim_sql, now_epoch, 180)
            self.assertEqual(oversized["order_id"], 9)
            malformed = await second.fetchrow(claim_sql, now_epoch, 180)
            self.assertEqual(malformed["order_id"], 10)

            await first.execute("ROLLBACK")
            retried = await second.fetchrow(claim_sql, now_epoch, 180)
            self.assertEqual(retried["order_id"], 1)

            await second.execute(
                "UPDATE grox_orders SET payload = payload || "
                "jsonb_build_object("
                "'github_publication_verified', TRUE, "
                "'github_publication_verification_status', 'verified') "
                "WHERE order_id IN (1, 2, 9, 10)"
            )
            # Order 3 has the only remaining structurally valid active lease.
            self.assertTrue(await second.fetchval(pending_sql))
            await second.execute(
                "UPDATE grox_orders SET payload = payload || "
                "jsonb_build_object('github_publication_verification_status', 'not_matched') "
                "WHERE order_id = 3"
            )
            self.assertFalse(await second.fetchval(pending_sql))
        finally:
            if first.is_in_transaction():
                await first.execute("ROLLBACK")
            await first.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await first.close()
            await second.close()


    async def test_github_recovery_compare_and_set_rejects_stale_project_identity(self):
        connection = await asyncpg.connect(os.environ["GROX_TEST_DATABASE_URL"])
        schema = f"grox_github_recovery_cas_{uuid.uuid4().hex}"

        try:
            await connection.execute(f'CREATE SCHEMA "{schema}"')
            await connection.execute(f'SET search_path TO "{schema}", public')
            await connection.execute(
                "CREATE TABLE grox_orders ("
                "order_id BIGINT PRIMARY KEY, status TEXT NOT NULL, "
                "payload JSONB NOT NULL, updated_at TIMESTAMPTZ)"
            )
            await connection.execute(
                "INSERT INTO grox_orders (order_id, status, payload) VALUES "
                "(1, 'INTERRUPTED', jsonb_build_object("
                "'project_repo_path', 'generated_projects/new_path', "
                "'project_branch', 'generated-projects/order_1', "
                "'project_commit_sha', repeat('a', 40), "
                "'github_publication_verification_claim_until_epoch', '1234567890'))"
            )

            final_update_sql = production_query_containing(
                "recover_uncertain_github_publications",
                "execute",
                "'github_publication_verified', $4::boolean",
            )
            result = await connection.execute(
                final_update_sql,
                1,
                "1234567890",
                "a" * 40,
                True,
                "verified",
                "github_published_token_required",
                "generated-projects/order_1",
                "generated_projects/old_path",
            )
            self.assertTrue(result.endswith(" 0"))

            persisted = await connection.fetchrow(
                "SELECT payload->>'project_repo_path' AS project_repo_path, "
                "payload->>'github_publication_verification_status' AS verification_status, "
                "payload->>'github_publication_verification_claim_until_epoch' AS claim "
                "FROM grox_orders WHERE order_id = 1"
            )
            self.assertEqual(persisted["project_repo_path"], "generated_projects/new_path")
            self.assertIsNone(persisted["verification_status"])
            self.assertEqual(persisted["claim"], "1234567890")

            # The same compare-and-set succeeds when the persisted identity
            # still matches the worker's checkpoint.
            accepted = await connection.execute(
                final_update_sql,
                1,
                "1234567890",
                "a" * 40,
                True,
                "verified",
                "github_published_token_required",
                "generated-projects/order_1",
                "generated_projects/new_path",
            )
            self.assertTrue(accepted.endswith(" 1"))
            verified = await connection.fetchrow(
                "SELECT payload->>'github_publication_verification_status' AS verification_status, "
                "payload->>'github_publication_verification_claim_until_epoch' AS claim, "
                "payload->>'render_recovery_manual_review' AS manual_review "
                "FROM grox_orders WHERE order_id = 1"
            )
            self.assertEqual(verified["verification_status"], "verified")
            self.assertIsNone(verified["claim"])
            self.assertEqual(verified["manual_review"], "true")
        finally:
            await connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await connection.close()


    async def test_sandbox_recovery_final_update_accepts_typed_json_values(self):
        connection = await asyncpg.connect(os.environ["GROX_TEST_DATABASE_URL"])
        schema = f"grox_sandbox_final_update_{uuid.uuid4().hex}"

        try:
            await connection.execute(f'CREATE SCHEMA "{schema}"')
            await connection.execute(f'SET search_path TO "{schema}", public')
            await connection.execute(
                "CREATE TABLE grox_orders ("
                "order_id BIGINT PRIMARY KEY, status TEXT NOT NULL, "
                "payload JSONB NOT NULL, updated_at TIMESTAMPTZ)"
            )
            request_id = "a" * 32
            claim_until = "1234567890"
            await connection.execute(
                "INSERT INTO grox_orders (order_id, status, payload) VALUES "
                "(1, 'INTERRUPTED', jsonb_build_object("
                "'sandbox_status', 'RUNNING', "
                "'sandbox_request_id', $1::text, "
                "'render_service_name', '', "
                "'render_service_id', '', "
                "'sandbox_recovery_claim_until_epoch', $2::text))",
                request_id,
                claim_until,
            )

            update_sql = production_query_containing(
                "recover_interrupted_sandbox_checkpoints",
                "execute",
                "'sandbox_status', $3::text",
            )
            result = await connection.execute(
                update_sql,
                1,
                request_id,
                "PASSED",
                9876,
                "https://github.com/example/repo/actions/runs/9876",
                "sandbox_passed_after_restart_deployment_not_resumed_token_unavailable",
                claim_until,
            )
            self.assertTrue(result.endswith(" 1"))
            persisted = await connection.fetchrow(
                "SELECT payload->>'sandbox_status' AS sandbox_status, "
                "payload->>'sandbox_run_id' AS sandbox_run_id, "
                "payload->>'sandbox_run_url' AS sandbox_run_url, "
                "payload->>'sandbox_recovery_manual_review_reason' AS review_reason "
                "FROM grox_orders WHERE order_id = 1"
            )
            self.assertEqual(persisted["sandbox_status"], "PASSED")
            self.assertEqual(persisted["sandbox_run_id"], "9876")
            self.assertEqual(
                persisted["sandbox_run_url"],
                "https://github.com/example/repo/actions/runs/9876",
            )
            self.assertEqual(
                persisted["review_reason"],
                "sandbox_passed_after_restart_deployment_not_resumed_token_unavailable",
            )
        finally:
            await connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await connection.close()


    async def test_render_recovery_final_link_rejects_replaced_claim_and_identity(self):
        connection = await asyncpg.connect(os.environ["GROX_TEST_DATABASE_URL"])
        schema = f"grox_render_recovery_fence_{uuid.uuid4().hex}"

        try:
            await connection.execute(f'CREATE SCHEMA "{schema}"')
            await connection.execute(f'SET search_path TO "{schema}", public')
            await connection.execute(
                "CREATE TABLE grox_orders ("
                "order_id BIGINT PRIMARY KEY, status TEXT NOT NULL, "
                "payload JSONB NOT NULL, updated_at TIMESTAMPTZ)"
            )
            await connection.execute(
                "INSERT INTO grox_orders (order_id, status, payload) VALUES "
                "(1, 'INTERRUPTED', jsonb_build_object("
                "'render_service_name', 'grox-order-1-abcdef', "
                "'project_branch', 'generated-projects/order_1_abcdef', "
                "'project_repo_path', 'generated_projects/order_1_abcdef', "
                "'render_service_id', '', "
                "'render_recovery_claim_until_epoch', '200.0'))"
            )
            update_sql = production_query_containing(
                "recover_unlinked_render_services",
                "execute",
                "payload->>'render_recovery_claim_until_epoch' = $4::text",
            )
            args = (
                1,
                json.dumps({
                    "render_service_id": "srv-1",
                    "deployment_url": "https://service.onrender.com",
                }),
                "",
                "100.0",
                "grox-order-1-abcdef",
                "generated-projects/order_1_abcdef",
                "generated_projects/order_1_abcdef",
            )
            stale = await connection.execute(update_sql, *args)
            self.assertTrue(stale.endswith(" 0"))
            current = await connection.execute(
                update_sql, *args[:3], "200.0", *args[4:]
            )
            self.assertTrue(current.endswith(" 1"))
            persisted = await connection.fetchrow(
                "SELECT status, payload->>'render_service_id' AS service_id "
                "FROM grox_orders WHERE order_id = 1"
            )
            self.assertEqual(persisted["status"], "DEPLOYMENT_RECOVERED")
            self.assertEqual(persisted["service_id"], "srv-1")
        finally:
            await connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await connection.close()


    async def test_render_recovery_does_not_override_concurrent_manual_review(self):
        connection = await asyncpg.connect(os.environ["GROX_TEST_DATABASE_URL"])
        schema = f"grox_render_recovery_manual_guard_{uuid.uuid4().hex}"

        try:
            await connection.execute(f'CREATE SCHEMA "{schema}"')
            await connection.execute(f'SET search_path TO "{schema}", public')
            await connection.execute(
                "CREATE TABLE grox_orders ("
                "order_id BIGINT PRIMARY KEY, status TEXT NOT NULL, "
                "payload JSONB NOT NULL, updated_at TIMESTAMPTZ)"
            )
            await connection.execute(
                "INSERT INTO grox_orders (order_id, status, payload) VALUES "
                "(1, 'INTERRUPTED', jsonb_build_object("
                "'render_service_name', 'grox-order-1-abcdef', "
                "'project_branch', 'generated-projects/order_1_abcdef', "
                "'project_repo_path', 'generated_projects/order_1_abcdef', "
                "'render_service_id', '', "
                "'render_recovery_claim_until_epoch', '200.0', "
                "'render_recovery_manual_review', TRUE))"
            )
            update_sql = production_query_containing(
                "recover_unlinked_render_services",
                "execute",
                "payload->>'render_recovery_claim_until_epoch' = $4::text",
            )
            result = await connection.execute(
                update_sql,
                1,
                json.dumps({
                    "render_service_id": "srv-1",
                    "deployment_url": "https://service.onrender.com",
                    "status": "DEPLOYMENT_RECOVERED",
                }),
                "",
                "200.0",
                "grox-order-1-abcdef",
                "generated-projects/order_1_abcdef",
                "generated_projects/order_1_abcdef",
            )
            self.assertTrue(result.endswith(" 0"))
            persisted = await connection.fetchrow(
                "SELECT status, payload->>'render_service_id' AS service_id, "
                "payload->>'render_recovery_manual_review' AS manual_review "
                "FROM grox_orders WHERE order_id = 1"
            )
            self.assertEqual(persisted["status"], "INTERRUPTED")
            self.assertEqual(persisted["service_id"], "")
            self.assertEqual(persisted["manual_review"], "true")
        finally:
            await connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await connection.close()


    async def test_recovered_render_completion_rejects_replaced_claim(self):
        connection = await asyncpg.connect(os.environ["GROX_TEST_DATABASE_URL"])
        schema = f"grox_render_verify_fence_{uuid.uuid4().hex}"

        try:
            await connection.execute(f'CREATE SCHEMA "{schema}"')
            await connection.execute(f'SET search_path TO "{schema}", public')
            await connection.execute(
                "CREATE TABLE grox_orders ("
                "order_id BIGINT PRIMARY KEY, status TEXT NOT NULL, "
                "payload JSONB NOT NULL, updated_at TIMESTAMPTZ)"
            )
            await connection.execute(
                "INSERT INTO grox_orders (order_id, status, payload) VALUES "
                "(1, 'DEPLOYMENT_RECOVERED', jsonb_build_object("
                "'status', 'DEPLOYMENT_RECOVERED', "
                "'recovered_verify_claim_until_epoch', '200.0', "
                "'render_service_id', 'srv-1', "
                "'deployment_url', 'https://service.onrender.com', "
                "'thread_id', '6001'))"
            )
            update_sql = production_query_containing(
                "verify_recovered_render_orders",
                "execute",
                "payload->>'recovered_verify_claim_until_epoch' = $2::text",
            )
            args = (
                1,
                "100.0",
                "srv-1",
                "https://service.onrender.com",
                "6001",
            )
            stale = await connection.execute(update_sql, *args)
            self.assertTrue(stale.endswith(" 0"))
            current = await connection.execute(
                update_sql, 1, "200.0", "srv-1",
                "https://service.onrender.com", "6001",
            )
            self.assertTrue(current.endswith(" 1"))
            persisted = await connection.fetchrow(
                "SELECT status, payload->>'status' AS payload_status "
                "FROM grox_orders WHERE order_id = 1"
            )
            self.assertEqual(persisted["status"], "COMPLETED")
            self.assertEqual(persisted["payload_status"], "COMPLETED")
        finally:
            await connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await connection.close()


    async def test_recovered_render_manual_review_rejects_replaced_claim(self):
        connection = await asyncpg.connect(os.environ["GROX_TEST_DATABASE_URL"])
        schema = f"grox_render_manual_fence_{uuid.uuid4().hex}"

        try:
            await connection.execute(f'CREATE SCHEMA "{schema}"')
            await connection.execute(f'SET search_path TO "{schema}", public')
            await connection.execute(
                "CREATE TABLE grox_orders ("
                "order_id BIGINT PRIMARY KEY, status TEXT NOT NULL, "
                "payload JSONB NOT NULL, updated_at TIMESTAMPTZ)"
            )
            await connection.execute(
                "INSERT INTO grox_orders (order_id, status, payload) VALUES "
                "(1, 'DEPLOYMENT_RECOVERED', jsonb_build_object("
                "'recovered_verify_claim_until_epoch', '200.0'))"
            )
            update_sql = production_query(
                "mark_recovered_order_for_manual_review", "execute"
            )
            stale = await connection.execute(
                update_sql, 1, "discord_thread_not_found", "100.0"
            )
            self.assertTrue(stale.endswith(" 0"))
            current = await connection.execute(
                update_sql, 1, "discord_thread_not_found", "200.0"
            )
            self.assertTrue(current.endswith(" 1"))
            persisted = await connection.fetchrow(
                "SELECT payload->>'recovered_verify_manual_review' AS manual_review "
                "FROM grox_orders WHERE order_id = 1"
            )
            self.assertEqual(persisted["manual_review"], "true")
        finally:
            await connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await connection.close()


if __name__ == "__main__":
    unittest.main()
