"""Unit tests for the production legacy order snapshot persistence adapter."""
from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

from order_snapshot_persistence import (
    LegacySnapshotWriteResult,
    UnexpectedOrderSnapshotCommandTag,
    LEGACY_ORDER_SNAPSHOT_UPSERT_SQL,
    persist_legacy_order_snapshot,
    OrderSnapshotWriteRejected,
    require_order_snapshot_saved,
)


class FakeConnection:
    def __init__(self, command_tag=None, error=None):
        self.command_tag = command_tag
        self.error = error
        self.calls = []

    async def execute(self, query, *args):
        self.calls.append((query, args))
        if self.error is not None:
            raise self.error
        return self.command_tag


class LegacyOrderSnapshotPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_insert_and_update_command_tag_is_reported_as_success(self):
        for command_tag in ("INSERT 0 1",):
            with self.subTest(command_tag=command_tag):
                connection = FakeConnection(command_tag=command_tag)
                result = await persist_legacy_order_snapshot(
                    connection,
                    order_id=12,
                    discord_message_id=34,
                    client_id=56,
                    status="IN_PROGRESS",
                    payload='{"version":2}',
                )
                self.assertIs(result, LegacySnapshotWriteResult.INSERTED_OR_UPDATED)
                self.assertEqual(len(connection.calls), 1)
                query, args = connection.calls[0]
                self.assertEqual(query, LEGACY_ORDER_SNAPSHOT_UPSERT_SQL)
                self.assertEqual(args, (12, 34, 56, "IN_PROGRESS", '{"version":2}'))

    async def test_terminal_guard_rejection_is_not_reported_as_success(self):
        connection = FakeConnection(command_tag="INSERT 0 0")
        result = await persist_legacy_order_snapshot(
            connection,
            order_id=12,
            discord_message_id=34,
            client_id=56,
            status="IN_PROGRESS",
            payload="{}",
        )
        self.assertIs(result, LegacySnapshotWriteResult.TERMINAL_GUARD_REJECTED)

    async def test_unexpected_command_tag_fails_closed(self):
        connection = FakeConnection(command_tag="UPDATE 1")
        with self.assertRaisesRegex(UnexpectedOrderSnapshotCommandTag, "Unexpected PostgreSQL command tag"):
            await persist_legacy_order_snapshot(
                connection,
                order_id=12,
                discord_message_id=34,
                client_id=56,
                status="IN_PROGRESS",
                payload="{}",
            )


    async def test_required_snapshot_accepts_inserted_or_updated(self):
        require_order_snapshot_saved(LegacySnapshotWriteResult.INSERTED_OR_UPDATED)

    async def test_required_snapshot_rejects_terminal_guard_noop(self):
        with self.assertRaises(OrderSnapshotWriteRejected):
            require_order_snapshot_saved(
                LegacySnapshotWriteResult.TERMINAL_GUARD_REJECTED
            )

    async def test_required_snapshot_rejects_unknown_result(self):
        with self.assertRaises(TypeError):
            require_order_snapshot_saved("unknown")

    async def test_cancellation_propagates_without_retry_or_translation(self):
        connection = FakeConnection(error=asyncio.CancelledError())
        with self.assertRaises(asyncio.CancelledError):
            await persist_legacy_order_snapshot(
                connection,
                order_id=12,
                discord_message_id=34,
                client_id=56,
                status="IN_PROGRESS",
                payload="{}",
            )


    async def test_save_order_does_not_retry_unknown_command_tag(self):
        source_path = Path(__file__).resolve().parents[1] / "main.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "save_order"
        )
        module = ast.fix_missing_locations(ast.Module(body=[function], type_ignores=[]))
        calls = []

        class FakeConnectionContext:
            async def __aenter__(self):
                return object()

            async def __aexit__(self, *args):
                return False

        class FakePool:
            def acquire(self):
                return FakeConnectionContext()

        async def persist(*args, **kwargs):
            calls.append((args, kwargs))
            raise UnexpectedOrderSnapshotCommandTag("unknown command tag")

        namespace = {
            "asyncio": asyncio,
            "db_pool": FakePool(),
            "json": json,
            "asdict": lambda order: {"order_id": order.order_id},
            "persist_legacy_order_snapshot": persist,
            "UnexpectedOrderSnapshotCommandTag": UnexpectedOrderSnapshotCommandTag,
        }
        exec(compile(module, str(source_path), "exec"), namespace)
        order = SimpleNamespace(
            order_id=12,
            discord_message_id=34,
            client_id=56,
            status="IN_PROGRESS",
        )

        with self.assertRaises(UnexpectedOrderSnapshotCommandTag):
            await namespace["save_order"](order)

        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
