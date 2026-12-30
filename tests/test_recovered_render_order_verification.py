import ast
import asyncio
from dataclasses import dataclass
import json
import re
from pathlib import Path
import unittest


@dataclass
class FakeOrder:
    order_id: int
    discord_message_id: int
    client_id: int
    client_name: str
    thread_id: int = 0
    render_service_id: str | None = None
    deployment_url: str | None = None
    project_commit_sha: str | None = None
    status: str = "DEPLOYMENT_RECOVERED"
    task: str = "Create a Discord bot"


class FakeThread:
    async def send(self, message):
        return None


class FakeDiscord:
    Thread = FakeThread

    class NotFound(Exception):
        pass

    class Forbidden(Exception):
        pass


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
        self.fetch_query = query
        self.fetch_calls = getattr(self, "fetch_calls", [])
        self.fetch_calls.append((query, args))
        pages = getattr(self, "pages", None)
        if pages is not None:
            return pages.pop(0) if pages else []
        if args and args[0] not in (None, 0):
            return []
        return self.rows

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


class FakeBot:
    def __init__(self, channel=None, error=None):
        self.channel = channel or FakeThread()
        self.error = error
        self.fetched = []

    async def fetch_channel(self, channel_id):
        self.fetched.append(channel_id)
        if self.error:
            raise self.error
        return self.channel


def load_verification_function(namespace):
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "verify_recovered_render_orders"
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


def valid_row(**overrides):
    payload = {
        "order_id": 3001,
        "discord_message_id": 4001,
        "client_id": 5001,
        "client_name": "owner",
        "thread_id": 6001,
        "render_service_id": "srv_generated_1",
        "deployment_url": "https://generated.example.onrender.com",
        "project_commit_sha": "a" * 40,
        "status": "DEPLOYMENT_RECOVERED",
    }
    row = {"order_id": 3001, "payload": payload, "reservation_count": 1, "bot_id": "123456789012345678", "claim_until_epoch": "54321.0"}
    row.update(overrides)
    return row


class RecoveredRenderOrderVerificationTests(unittest.IsolatedAsyncioTestCase):
    def make_namespace(self, rows, *, ready=True, channel=None, fetch_error=None,
                       readiness=True, execute_result="UPDATE 1"):
        pool = FakePool(rows, execute_result)
        bot = FakeBot(channel, fetch_error)
        readiness_calls = []
        notifications = []

        async def wait_ready(url, thread, **kwargs):
            readiness_calls.append((url, kwargs))
            return readiness

        async def notify(thread, message):
            notifications.append(message)

        async def quarantine_invalid_recovered_orders():
            return 0

        pool.connection.manual_review_calls = []

        async def mark_recovered_order_for_manual_review(order_id, reason, claim_until_epoch):
            pool.connection.manual_review_calls.append((order_id, reason, claim_until_epoch))

        namespace = {
            "asyncio": asyncio,
            "json": json,
            "re": re,
            "Order": FakeOrder,
            "discord": FakeDiscord,
            "db_pool": pool,
            "RECOVERED_ORDER_VERIFY_PAGE_SIZE": 5,
            "RECOVERY_CLAIM_LEASE_MINUTES": 20,
            "discord_ready": ready,
            "recovered_order_verification_lock": asyncio.Lock(),
            "bot": bot,
            "wait_for_generated_service_ready": wait_ready,
            "notify_order_progress": notify,
            "completed_message": lambda order: f"completed {order.order_id}",
            "is_bot2_project": lambda task: "bot 2" in task.casefold(),
            "mark_invalid_recovered_render_orders_for_manual_review": quarantine_invalid_recovered_orders,
            "mark_recovered_order_for_manual_review": mark_recovered_order_for_manual_review,
        }
        function = load_verification_function(namespace)
        return function, pool, bot, readiness_calls, notifications

    def assert_only_claim_release(self, pool):
        self.assertEqual(len(pool.connection.executed), 1)
        query, args = pool.connection.executed[0]
        self.assertIn("SET payload = payload - 'recovered_verify_claim_until_epoch'", query)
        self.assertEqual(args, (3001, "54321.0"))

    async def test_verification_query_uses_keyset_pagination_and_page_limit(self):
        function, pool, _bot, _calls, _notifications = self.make_namespace([])

        needs_retry = await function()

        self.assertFalse(needs_retry)
        query = pool.connection.fetch_query
        self.assertIn("ORDER BY candidate.order_id ASC", query)
        self.assertIn("recovered_verify_claim_until_epoch", query)
        self.assertIn("candidate.order_id > $1", query)
        self.assertIn("LIMIT $2", query)
        self.assertIn("CROSS JOIN LATERAL", query)
        self.assertIn("COUNT(*) AS reservation_count", query)
        self.assertIn("candidate.payload->>'order_id' = candidate.order_id::text", query)
        self.assertIn("candidate.payload->>'discord_message_id' = candidate.discord_message_id::text", query)
        self.assertIn("candidate.payload->>'client_id' = candidate.client_id::text", query)
        self.assertIn("reservation.reservation_count = 1", query)
        self.assertIn("reservation.bot_id !~ '[^0-9]'", query)
        self.assertIn("LENGTH(reservation.bot_id) BETWEEN 17 AND 20", query)
        self.assertIn("FOR UPDATE OF candidate SKIP LOCKED", query)
        self.assertEqual(pool.connection.fetch_calls[0][1], (0, 5, 20))

    async def test_verification_releases_only_its_own_claim(self):
        function, pool, _bot, _calls, notifications = self.make_namespace([
            valid_row(claim_until_epoch="54321.0")
        ])

        needs_retry = await function()

        self.assertFalse(needs_retry)
        release_calls = [
            (query, args) for query, args in pool.connection.executed
            if "SET payload = payload - 'recovered_verify_claim_until_epoch'" in query
        ]
        self.assertEqual(len(release_calls), 1)
        self.assertIn("payload->>'recovered_verify_claim_until_epoch' = $2", release_calls[0][0])
        self.assertEqual(release_calls[0][1], (3001, "54321.0"))
        completion_query, completion_args = pool.connection.executed[0]
        self.assertIn("payload->>'recovered_verify_claim_until_epoch' = $2::text", completion_query)
        self.assertIn("payload->>'render_service_id' = $3::text", completion_query)
        self.assertIn("payload->>'deployment_url' = $4::text", completion_query)
        self.assertIn("payload->>'thread_id' = $5::text", completion_query)
        self.assertEqual(completion_args, (3001, "54321.0", "srv_generated_1", "https://generated.example.onrender.com", "6001"))
        self.assertEqual(notifications, ["completed 3001"])

    async def test_verification_reads_multiple_bounded_pages(self):
        first = valid_row()
        second = valid_row()
        second["order_id"] = 3002
        second["payload"] = dict(first["payload"], order_id=3002, thread_id=6002)
        function, pool, bot, _calls, notifications = self.make_namespace([first])
        pool.connection.pages = [[first], [second]]
        function.__globals__["RECOVERED_ORDER_VERIFY_PAGE_SIZE"] = 1

        needs_retry = await function()

        self.assertFalse(needs_retry)
        self.assertEqual(bot.fetched, [6001, 6002])
        self.assertEqual([args[0] for _, args in pool.connection.fetch_calls], [0, 3001, 3002])
        self.assertTrue(all(args[2] == 20 for _, args in pool.connection.fetch_calls))
        self.assertEqual(len(pool.connection.executed), 4)
        self.assertEqual(notifications, ["completed 3001", "completed 3002"])
        self.assertTrue(all("LIMIT $2" in query for query, _ in pool.connection.fetch_calls))

    async def test_cancellation_releases_current_verification_claim(self):
        function, pool, _bot, _calls, _notifications = self.make_namespace([
            valid_row(claim_until_epoch="54321.0")
        ])

        async def cancel_readiness(*args, **kwargs):
            raise asyncio.CancelledError()

        function.__globals__["wait_for_generated_service_ready"] = cancel_readiness

        with self.assertRaises(asyncio.CancelledError):
            await function()

        release_calls = [
            (query, args) for query, args in pool.connection.executed
            if "recovered_verify_claim_until_epoch" in query
        ]
        self.assertEqual(len(release_calls), 1)
        self.assertEqual(release_calls[0][1], (3001, "54321.0"))
        self.assertIn(
            "payload->>'recovered_verify_claim_until_epoch' = $2",
            release_calls[0][0],
        )

    async def test_multiple_token_reservations_fail_closed_as_ambiguous(self):
        function, pool, bot, calls, notifications = self.make_namespace([
            valid_row(reservation_count=2)
        ])

        needs_retry = await function()

        self.assertFalse(needs_retry)
        self.assertEqual(bot.fetched, [])
        self.assertEqual(calls, [])
        self.assert_only_claim_release(pool)
        self.assertEqual(notifications, [])

    async def test_zero_token_reservations_fail_closed(self):
        function, pool, bot, calls, _notifications = self.make_namespace([
            valid_row(reservation_count=0, bot_id=None)
        ])

        needs_retry = await function()

        self.assertFalse(needs_retry)
        self.assertEqual(bot.fetched, [])
        self.assertEqual(calls, [])
        self.assert_only_claim_release(pool)

    async def test_leased_verification_orders_remain_pending_for_retry(self):
        function, pool, bot, calls, _notifications = self.make_namespace([])
        pool.connection.pending_exists = True

        needs_retry = await function()

        self.assertTrue(needs_retry)
        self.assertIn("status = 'DEPLOYMENT_RECOVERED'", pool.connection.pending_query)
        self.assertIn("recovered_verify_manual_review", pool.connection.pending_query)
        self.assertNotIn("recovered_verify_claim_until_epoch", pool.connection.pending_query)
        self.assertNotIn("> EXTRACT(EPOCH FROM NOW())", pool.connection.pending_query)
        self.assertEqual(pool.connection.pending_args, ())
        self.assertEqual(bot.fetched, [])
        self.assertEqual(calls, [])

    async def test_missing_reserved_bot_id_fails_closed(self):
        function, pool, bot, calls, _notifications = self.make_namespace([
            valid_row(bot_id=None)
        ])

        await function()

        self.assertEqual(bot.fetched, [])
        self.assertEqual(calls, [])
        self.assert_only_claim_release(pool)

    async def test_short_reserved_bot_id_fails_closed(self):
        function, pool, bot, calls, _notifications = self.make_namespace([
            valid_row(bot_id="1234567890123456")
        ])

        await function()

        self.assertEqual(bot.fetched, [])
        self.assertEqual(calls, [])
        self.assert_only_claim_release(pool)

    async def test_missing_discord_thread_moves_order_to_manual_review(self):
        function, pool, bot, calls, _notifications = self.make_namespace(
            [valid_row()], fetch_error=FakeDiscord.NotFound()
        )

        needs_retry = await function()

        self.assertFalse(needs_retry)
        self.assertEqual(bot.fetched, [6001])
        self.assertEqual(calls, [])
        self.assertEqual(pool.connection.manual_review_calls, [(3001, "discord_thread_not_found", "54321.0")])

    async def test_forbidden_discord_thread_moves_order_to_manual_review(self):
        function, pool, _bot, calls, _notifications = self.make_namespace(
            [valid_row()], fetch_error=FakeDiscord.Forbidden()
        )

        needs_retry = await function()

        self.assertFalse(needs_retry)
        self.assertEqual(calls, [])
        self.assertEqual(pool.connection.manual_review_calls, [(3001, "discord_thread_forbidden", "54321.0")])

    async def test_non_thread_channel_moves_order_to_manual_review(self):
        function, pool, _bot, calls, _notifications = self.make_namespace(
            [valid_row()], channel=object()
        )

        needs_retry = await function()

        self.assertFalse(needs_retry)
        self.assertEqual(calls, [])
        self.assertEqual(pool.connection.manual_review_calls, [(3001, "discord_channel_not_thread", "54321.0")])

    async def test_transient_discord_thread_lookup_error_requests_retry(self):
        function, pool, bot, calls, _notifications = self.make_namespace(
            [valid_row()], fetch_error=RuntimeError("temporary Discord API failure")
        )

        needs_retry = await function()

        self.assertTrue(needs_retry)
        self.assertEqual(bot.fetched, [6001])
        self.assertEqual(calls, [])
        self.assert_only_claim_release(pool)

    async def test_unconfirmed_gateway_does_not_complete_order(self):
        function, pool, _bot, calls, _notifications = self.make_namespace(
            [valid_row()], readiness=False
        )

        needs_retry = await function()

        self.assertTrue(needs_retry)
        self.assertEqual(calls[0][1]["expected_bot_id"], "123456789012345678")
        self.assert_only_claim_release(pool)

    async def test_completes_only_after_matching_bot_readiness(self):
        function, pool, bot, calls, notifications = self.make_namespace(
            [valid_row()], readiness=True
        )

        needs_retry = await function()

        self.assertFalse(needs_retry)
        self.assertEqual(bot.fetched, [6001])
        self.assertEqual(calls[0][0], "https://generated.example.onrender.com")
        self.assertTrue(calls[0][1]["require_discord_ready"])
        self.assertEqual(calls[0][1]["health_path"], "/")

    async def test_bot2_recovery_uses_health_endpoint(self):
        row = valid_row()
        row["payload"]["task"] = "Create Bot 2 Discord bot"
        function, pool, _bot, calls, notifications = self.make_namespace(
            [row], readiness=True
        )

        await function()

        self.assertEqual(calls[0][1]["health_path"], "/health")
        self.assertEqual(calls[0][1]["expected_bot_id"], "123456789012345678")
        self.assertEqual(calls[0][1]["max_wait_seconds"], 120)
        self.assertEqual(len(pool.connection.executed), 2)
        completion_query, completion_args = pool.connection.executed[0]
        self.assertIn("status = 'DEPLOYMENT_RECOVERED'", completion_query)
        self.assertEqual(completion_args, (3001, "54321.0", "srv_generated_1", "https://generated.example.onrender.com", "6001"))
        self.assertEqual(notifications, ["completed 3001"])


    async def test_manual_review_marker_added_concurrently_prevents_completion(self):
        function, pool, _bot, _calls, notifications = self.make_namespace(
            [valid_row()], readiness=True, execute_result="UPDATE 0"
        )

        await function()

        completion_query = pool.connection.executed[0][0]
        self.assertIn("recovered_verify_manual_review", completion_query)
        self.assertIn(") <> 'true'::jsonb", completion_query)
        self.assertEqual(notifications, [])

    async def test_does_not_complete_if_order_status_changed_concurrently(self):
        function, pool, _bot, _calls, notifications = self.make_namespace(
            [valid_row()], readiness=True, execute_result="UPDATE 0"
        )

        await function()

        self.assertEqual(pool.connection.executed[0][1], (3001, "54321.0", "srv_generated_1", "https://generated.example.onrender.com", "6001"))
        self.assertEqual(notifications, [])


    async def test_recovered_order_without_verified_commit_moves_to_manual_review(self):
        row = valid_row()
        row["payload"].pop("project_commit_sha", None)
        function, pool, _bot, readiness_calls, notifications = self.make_namespace([row])

        needs_retry = await function()

        self.assertFalse(needs_retry)
        self.assertEqual(
            pool.connection.manual_review_calls,
            [(3001, "missing_or_invalid_project_commit_sha", "54321.0")],
        )
        self.assertEqual(readiness_calls, [])
        self.assertEqual(notifications, [])

    async def test_stale_verification_claim_cannot_complete_order(self):
        function, pool, _bot, _calls, notifications = self.make_namespace(
            [valid_row()], execute_result="UPDATE 0"
        )

        needs_retry = await function()

        self.assertFalse(needs_retry)
        completion_query, completion_args = pool.connection.executed[0]
        self.assertIn("recovered_verify_claim_until_epoch", completion_query)
        self.assertEqual(completion_args[1], "54321.0")
        self.assertEqual(notifications, [])

if __name__ == "__main__":
    unittest.main()
