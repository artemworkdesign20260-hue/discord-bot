import ast
import asyncio
from dataclasses import dataclass
import json
from pathlib import Path
import unittest
import uuid

from render_deploy import render_service_url_matches_name


class OrderLeaseFinalizationUncertain(RuntimeError):
    pass


class OrderLeaseFinalizationPreparationFailed(RuntimeError):
    pass


@dataclass
class FakeOrder:
    order_id: int
    discord_message_id: int
    client_id: int
    client_name: str
    thread_id: int = 0
    render_service_id: str | None = None
    render_service_name: str | None = None
    deployment_url: str | None = None
    project_commit_sha: str | None = None
    task: str = "Create a Discord bot"
    status: str = "DEPLOYMENT_RECOVERED"
    error_type: str | None = None
    error_stage: str | None = None


class FakeMessage:
    def __init__(self, content, author_id):
        self.content = content
        self.author = type("FakeAuthor", (), {"id": author_id})()


class FakeThread:
    def __init__(self, send_error=None, history_messages=None, history_error=None):
        self.id = 6001
        self.send_error = send_error
        self.history_messages = list(history_messages or [])
        self.history_error = history_error
        self.sent = []

    async def history(self, limit=100):
        if self.history_error:
            raise self.history_error
        messages = self.history_messages if limit is None else self.history_messages[:limit]
        for message in messages:
            yield message

    async def send(self, message, **kwargs):
        self.sent.append((message, kwargs))
        if self.send_error:
            raise self.send_error
        return None


class FakeDiscord:
    Thread = FakeThread

    class NotFound(Exception):
        pass

    class Forbidden(Exception):
        pass


class FakeTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakeConnection:
    def __init__(self, rows, execute_result="UPDATE 1",
                 advisory_claim=True, current_status="DEPLOYMENT_RECOVERED",
                 notification_state=None, status_on_claim=None):
        self.rows = rows
        self.execute_result = execute_result
        self.advisory_claim = advisory_claim
        self.current_status = current_status
        self.notification_state = notification_state
        self.status_on_claim = status_on_claim
        self.executed = []
        self.fetch_calls = []
        self.fetchval_calls = []
        self.unlock_calls = []

    async def fetchval(self, query, *args):
        self.fetchval_calls.append((query, args))
        if "pg_try_advisory_lock" in query:
            return self.advisory_claim
        if "SELECT status FROM grox_orders" in query:
            return self.current_status
        if "SELECT state" in query and "grox_order_operations" in query:
            return self.notification_state
        raise AssertionError(f"Unexpected fetchval query: {query}")

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def fetch(self, query, *args):
        self.fetch_calls.append((query, args))
        return self.rows if len(self.fetch_calls) == 1 else []

    async def execute(self, query, order_id):
        if "pg_advisory_unlock" in query:
            self.unlock_calls.append((query, order_id))
            return "SELECT 1"
        self.executed.append((query, order_id))
        return self.execute_result


class FakePool:
    def __init__(self, rows, execute_result="UPDATE 1",
                 advisory_claim=True, current_status="DEPLOYMENT_RECOVERED",
                 notification_state=None, status_on_claim=None):
        self.connection = FakeConnection(
            rows, execute_result, advisory_claim, current_status, notification_state,
            status_on_claim,
        )

    def acquire(self):
        return self.connection


class FakeLeaseContext:
    def __init__(self, connection):
        self.connection = connection
        self.heartbeat_started = False
        self.heartbeat_stopped = False

    def start_heartbeat(self, _worker_task):
        self.heartbeat_started = True

    async def stop_heartbeat(self):
        self.heartbeat_stopped = True


class FakeLeaseWriter:
    def __init__(self, lease_context, uncertain_finalization=False, preparation_failed=False):
        self.lease_context = lease_context
        self.uncertain_finalization = uncertain_finalization
        self.preparation_failed = preparation_failed
        self.terminal_status = None

    async def save(self, order):
        if order.status == "IN_PROGRESS":
            return
        if order.status in {"COMPLETED", "INTERRUPTED"}:
            if order.status == "COMPLETED" and self.preparation_failed:
                raise OrderLeaseFinalizationPreparationFailed(
                    "terminal snapshot could not be serialized; no database write was attempted"
                )
            if order.status == "COMPLETED" and self.uncertain_finalization:
                raise OrderLeaseFinalizationUncertain("terminal commit acknowledgement lost")
            if order.status == "COMPLETED" and self.lease_context.connection.execute_result == "UPDATE 0":
                raise RuntimeError("lease finalization compare-and-set rejected")
            self.terminal_status = order.status
            self.lease_context.connection.executed.append(
                (f"LEASE FINALIZE status = '{order.status}'", order.order_id)
            )


class FakeBot:
    def __init__(self, channel=None, error=None):
        self.channel = channel or FakeThread()
        self.error = error
        self.fetched = []
        self.user = type("FakeUser", (), {"id": 9999})()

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
        "render_service_name": "grox-order-3001-abcdef",
        "deployment_url": "https://grox-order-3001-abcdef.onrender.com",
        "project_commit_sha": "a" * 40,
        "task": "Create a Discord bot",
        "status": "DEPLOYMENT_RECOVERED",
    }
    row = {"order_id": 3001, "payload": payload, "bot_id": "123456789012345678"}
    row.update(overrides)
    return row


class RecoveredRenderOrderVerificationTests(unittest.IsolatedAsyncioTestCase):
    def make_namespace(self, rows, *, ready=True, channel=None, fetch_error=None,
                       readiness=True, execute_result="UPDATE 1",
                       advisory_claim=True, current_status="DEPLOYMENT_RECOVERED",
                       notification_state=None, status_on_claim=None,
                       uncertain_finalization=False, preparation_failed=False):
        pool = FakePool(
            rows, execute_result, advisory_claim, current_status,
            notification_state, status_on_claim,
        )
        bot = FakeBot(channel, fetch_error)
        readiness_calls = []
        notifications = []

        async def wait_ready(url, thread, **kwargs):
            readiness_calls.append((url, kwargs))
            return readiness

        async def retry_discord_request(request, *args, **kwargs):
            result = await request(*args, **kwargs)
            notifications.append((args[0], kwargs))
            return result

        async def send_discord_message_once(thread, content, nonce):
            if thread.send_error:
                raise thread.send_error
            thread.sent.append((content, {"nonce": nonce, "enforce_nonce": True}))
            notifications.append((content, {"nonce": nonce, "enforce_nonce": True}))
            return {"message_id": "987654321", "channel_id": str(thread.id)}


        async def claim_resumable_order_lease_context(
            pool, *, order_id, owner_id, expected_status=None
        ):
            if pool.connection.status_on_claim is not None:
                pool.connection.current_status = pool.connection.status_on_claim
            if (
                expected_status is not None
                and pool.connection.current_status != expected_status
            ):
                return None
            return FakeLeaseContext(pool.connection)

        async def fenced_completion_notice(
            writer, *, order_id, channel, bot_user_id, content,
            send_once, definitive_no_effect, history_limit=100,
            reconcile_planned=False,
        ):
            state = pool.connection.notification_state

            async def find_exact_notice():
                async for message in channel.history(limit=history_limit):
                    if message.author.id == bot_user_id and message.content == content:
                        return {
                            "message_id": "987654321",
                            "channel_id": str(channel.id),
                            "reconciled": True,
                        }
                return None

            if state == "CONFIRMED":
                return {"message_id": "987654321", "channel_id": str(channel.id)}
            if state in {"SUBMISSION_POSSIBLE", "OUTCOME_UNKNOWN", "REJECTED_NO_EFFECT"}:
                recovered = await find_exact_notice()
                if recovered is not None:
                    return recovered
                raise RuntimeError("completion notice remains unresolved")
            if reconcile_planned:
                recovered = await find_exact_notice()
                if recovered is not None:
                    return recovered
            nonce = f"nonce-{order_id}-{channel.id}"
            return await send_once(content, nonce)

        namespace = {
            "asyncio": asyncio,
            "uuid": uuid,
            "json": json,
            "re": __import__("re"),
            "render_service_url_matches_name": render_service_url_matches_name,
            "Order": FakeOrder,
            "discord": FakeDiscord,
            "db_pool": pool,
            "discord_ready": ready,
            "recovered_order_verification_lock": asyncio.Lock(),
            "bot": bot,
            "is_bot2_project": lambda task: "bot 2" in task.lower(),
            "wait_for_generated_service_ready": wait_ready,
            "retry_discord_request": retry_discord_request,
            "send_discord_message_once": send_discord_message_once,
            "send_order_completion_notice": fenced_completion_notice,
            "discord_notification_definitive_no_effect": lambda _error: False,
            "OrderLeaseContext": type(
                "FakeOrderLeaseContextFactory",
                (),
                {"claim_resumable": staticmethod(claim_resumable_order_lease_context)},
            ),
            "OrderLeaseWriter": lambda context: FakeLeaseWriter(
                context, uncertain_finalization=uncertain_finalization,
                preparation_failed=preparation_failed,
            ),
            "OrderLeaseFinalizationUncertain": OrderLeaseFinalizationUncertain,
            "OrderLeaseFinalizationPreparationFailed": OrderLeaseFinalizationPreparationFailed,
            "completed_message": lambda order: f"completed {order.order_id}",
        }
        function = load_verification_function(namespace)
        return function, pool, bot, readiness_calls, notifications

    async def test_missing_reserved_bot_id_fails_closed(self):
        function, pool, bot, calls, _notifications = self.make_namespace([
            valid_row(bot_id=None)
        ])

        await function()

        self.assertEqual(bot.fetched, [])
        self.assertEqual(calls, [])
        self.assertEqual(pool.connection.executed, [])

    async def test_missing_published_commit_sha_fails_closed(self):
        function, pool, bot, calls, _notifications = self.make_namespace([
            valid_row(payload={
                **valid_row()["payload"],
                "project_commit_sha": None,
            })
        ])

        await function()

        self.assertEqual(bot.fetched, [])
        self.assertEqual(calls, [])
        self.assertEqual(pool.connection.executed, [])

    async def test_mismatched_render_url_fails_closed_before_health_check(self):
        row = valid_row(payload={
            **valid_row()["payload"],
            "deployment_url": "https://attacker.example",
        })
        function, pool, bot, calls, _notifications = self.make_namespace([row])

        await function()

        self.assertEqual(bot.fetched, [])
        self.assertEqual(calls, [])
        self.assertEqual(pool.connection.executed, [])

    async def test_missing_discord_thread_does_not_complete_order(self):
        function, pool, bot, calls, _notifications = self.make_namespace(
            [valid_row()], fetch_error=FakeDiscord.NotFound()
        )

        await function()

        self.assertEqual(bot.fetched, [6001])
        self.assertEqual(calls, [])
        self.assertEqual(pool.connection.executed, [])

    async def test_bot2_recovery_uses_health_endpoint(self):
        row = valid_row(payload={
            **valid_row()["payload"],
            "task": "Create a Bot 2 Discord bot",
        })
        function, pool, _bot, calls, _notifications = self.make_namespace([row])

        await function()

        self.assertEqual(calls[0][1]["health_path"], "/health")
        self.assertEqual(pool.connection.executed and len(pool.connection.executed), 1)

    async def test_unconfirmed_gateway_does_not_complete_order(self):
        function, pool, _bot, calls, _notifications = self.make_namespace(
            [valid_row()], readiness=False
        )

        await function()

        self.assertEqual(calls[0][1]["expected_bot_id"], "123456789012345678")
        self.assertEqual(pool.connection.executed, [])

    async def test_completes_only_after_matching_bot_readiness(self):
        function, pool, bot, calls, notifications = self.make_namespace(
            [valid_row()], readiness=True
        )

        await function()

        self.assertEqual(bot.fetched, [6001])
        self.assertEqual(calls[0][0], "https://grox-order-3001-abcdef.onrender.com")
        self.assertTrue(calls[0][1]["require_discord_ready"])
        self.assertEqual(calls[0][1]["expected_bot_id"], "123456789012345678")
        self.assertEqual(calls[0][1]["expected_commit_sha"], "a" * 40)
        self.assertEqual(len(pool.connection.executed), 1)
        self.assertEqual(pool.connection.executed[0], ("LEASE FINALIZE status = 'COMPLETED'", 3001))
        self.assertIn("pg_try_advisory_lock", pool.connection.fetchval_calls[0][0])
        self.assertEqual(len(pool.connection.unlock_calls), 1)
        self.assertEqual(pool.connection.unlock_calls[0][1], 3001)
        self.assertEqual(pool.connection.fetchval_calls[1][1], (3001,))
        self.assertEqual(notifications, [("completed 3001", {"nonce": "nonce-3001-6001", "enforce_nonce": True})])
        self.assertEqual(len(pool.connection.fetch_calls), 2)
        self.assertEqual(pool.connection.fetch_calls[1][1], (3001,))

    async def test_existing_completion_notice_is_reconciled_without_resending(self):
        existing_notice = FakeMessage("completed 3001", 9999)
        thread = FakeThread(history_messages=[existing_notice])
        function, pool, _bot, _calls, notifications = self.make_namespace(
            [valid_row()], channel=thread, readiness=True
        )

        await function()

        self.assertEqual(thread.sent, [])
        self.assertEqual(notifications, [])
        self.assertEqual(pool.connection.executed, [("LEASE FINALIZE status = 'COMPLETED'", 3001)])

    async def test_history_lookup_failure_does_not_send_or_complete(self):
        thread = FakeThread(history_error=RuntimeError("History unavailable"))
        function, pool, _bot, _calls, notifications = self.make_namespace(
            [valid_row()], channel=thread, readiness=True
        )

        await function()

        self.assertEqual(thread.sent, [])
        self.assertEqual(notifications, [])
        self.assertEqual(pool.connection.executed[0][0], "LEASE FINALIZE status = 'INTERRUPTED'")
        self.assertEqual(len(pool.connection.unlock_calls), 1)

    async def test_similar_notice_from_another_author_does_not_suppress_send(self):
        other_author_notice = FakeMessage("completed 3001", 1234)
        thread = FakeThread(history_messages=[other_author_notice])
        function, pool, _bot, _calls, notifications = self.make_namespace(
            [valid_row()], channel=thread, readiness=True
        )

        await function()

        self.assertEqual(len(thread.sent), 1)
        self.assertEqual(notifications, [("completed 3001", {"nonce": "nonce-3001-6001", "enforce_nonce": True})])
        self.assertEqual(pool.connection.executed, [("LEASE FINALIZE status = 'COMPLETED'", 3001)])

    async def test_does_not_complete_if_order_status_changed_concurrently(self):
        function, pool, _bot, _calls, notifications = self.make_namespace(
            [valid_row()], readiness=True, execute_result="UPDATE 0"
        )

        await function()

        self.assertEqual(pool.connection.executed, [("LEASE FINALIZE status = 'INTERRUPTED'", 3001)])
        self.assertEqual(notifications, [("completed 3001", {"nonce": "nonce-3001-6001", "enforce_nonce": True})])


    async def test_unresolved_completion_operation_blocks_recovery_resend(self):
        function, pool, _bot, _calls, notifications = self.make_namespace(
            [valid_row()], readiness=True, notification_state="OUTCOME_UNKNOWN"
        )

        await function()

        self.assertEqual(notifications, [])
        self.assertEqual(pool.connection.executed, [("LEASE FINALIZE status = 'INTERRUPTED'", 3001)])
        self.assertEqual(len(pool.connection.unlock_calls), 1)

    async def test_confirmed_completion_operation_does_not_send_again(self):
        function, pool, _bot, _calls, notifications = self.make_namespace(
            [valid_row()], readiness=True, notification_state="CONFIRMED"
        )

        await function()

        self.assertEqual(notifications, [])
        self.assertEqual(pool.connection.executed, [("LEASE FINALIZE status = 'COMPLETED'", 3001)])

    async def test_uncertain_terminal_cas_does_not_rewrite_interrupted_or_resend_notice(self):
        thread = FakeThread()
        function, pool, _bot, _calls, notifications = self.make_namespace(
            [valid_row()], channel=thread, readiness=True, uncertain_finalization=True
        )

        await function()

        self.assertEqual(len(thread.sent), 1)
        self.assertEqual(len(notifications), 1)
        self.assertEqual(pool.connection.executed, [])
        self.assertEqual(len(pool.connection.unlock_calls), 1)

    async def test_terminal_snapshot_preparation_failure_does_not_retry_or_send_contradictory_notice(self):
        thread = FakeThread()
        function, pool, _bot, _calls, notifications = self.make_namespace(
            [valid_row()],
            channel=thread,
            readiness=True,
            preparation_failed=True,
        )

        await function()

        self.assertEqual(len(thread.sent), 1)
        self.assertEqual(len(notifications), 1)
        self.assertEqual(pool.connection.executed, [])
        self.assertEqual(len(pool.connection.unlock_calls), 1)

    async def test_completion_notice_failure_keeps_order_recoverable(self):
        failing_thread = FakeThread(send_error=RuntimeError("Discord unavailable"))
        function, pool, bot, calls, notifications = self.make_namespace(
            [valid_row()], channel=failing_thread, readiness=True
        )

        await function()

        self.assertEqual(bot.fetched, [6001])
        self.assertEqual(len(calls), 1)
        self.assertEqual(pool.connection.executed, [("LEASE FINALIZE status = 'INTERRUPTED'", 3001)])
        self.assertEqual(len(pool.connection.unlock_calls), 1)
        self.assertEqual(notifications, [])


    async def test_recovery_claim_rejects_status_change_after_preflight_check(self):
        function, pool, bot, calls, notifications = self.make_namespace(
            [valid_row()],
            status_on_claim="IN_PROGRESS",
        )

        await function()

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "https://grox-order-3001-abcdef.onrender.com")
        self.assertEqual(notifications, [])
        self.assertEqual(pool.connection.executed, [])
        self.assertEqual(pool.connection.unlock_calls[0][1], 3001)

    async def test_second_grox_instance_skips_order_when_advisory_lock_is_held(self):
        function, pool, _bot, calls, notifications = self.make_namespace(
            [valid_row()], advisory_claim=False
        )

        await function()

        self.assertEqual(len(pool.connection.fetchval_calls), 1)
        self.assertEqual(pool.connection.executed, [])
        self.assertEqual(pool.connection.unlock_calls, [])
        self.assertEqual(notifications, [])

    async def test_changed_status_is_rechecked_after_advisory_lock(self):
        function, pool, _bot, _calls, notifications = self.make_namespace(
            [valid_row()], current_status="COMPLETED"
        )

        await function()

        self.assertEqual(len(pool.connection.fetchval_calls), 2)
        self.assertEqual(pool.connection.executed, [])
        self.assertEqual(len(pool.connection.unlock_calls), 1)
        self.assertEqual(notifications, [])


if __name__ == "__main__":
    unittest.main()
