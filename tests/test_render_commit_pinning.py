import ast
import asyncio
import json
from pathlib import Path
import re
import unittest


SHA = "a" * 40


class FakeResponse:
    def __init__(self, status=200, payload=None):
        self.status = status
        self.payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self, content_type=None):
        return self.payload

    async def text(self):
        return json.dumps(self.payload)


class FakeSession:
    def __init__(self, get_responses, post_response=None, patch_response=None):
        self.get_responses = list(get_responses)
        self.post_response = post_response
        self.patch_response = patch_response
        self.get_calls = []
        self.post_calls = []
        self.patch_calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def get(self, url, **kwargs):
        self.get_calls.append((url, kwargs))
        if not self.get_responses:
            raise AssertionError("Unexpected GET " + url)
        return self.get_responses.pop(0)

    def patch(self, url, **kwargs):
        self.patch_calls.append((url, kwargs))
        if self.patch_response is None:
            raise AssertionError("Unexpected PATCH " + url)
        return self.patch_response

    def post(self, url, **kwargs):
        self.post_calls.append((url, kwargs))
        if self.post_response is None:
            raise AssertionError("Unexpected POST " + url)
        return self.post_response


class FakeTransaction:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        self.connection.transaction_started += 1
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.connection.transaction_finished += 1
        self.connection.transaction_error = exc_type is not None
        return False


class FakeConnection:
    def __init__(self):
        self.execute_calls = []
        self.fetchval_calls = []
        self.lock_acquired = True
        self.transaction_started = 0
        self.transaction_finished = 0
        self.transaction_error = False

    def transaction(self):
        return FakeTransaction(self)

    async def execute(self, query, *args):
        self.execute_calls.append((query, args))
        return "SELECT 1"

    async def fetchval(self, query, *args):
        self.fetchval_calls.append((query, args))
        return self.lock_acquired


class FakeAcquire:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakePool:
    def __init__(self):
        self.connection = FakeConnection()

    def acquire(self):
        return FakeAcquire(self.connection)


class FakeAiohttp:
    class ClientTimeout:
        def __init__(self, total=None):
            self.total = total

    def __init__(self, session):
        self.session = session

    def ClientSession(self, timeout=None):
        return self.session


def load_trigger(session, pool=None):
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    functions = [
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name in {
            "trigger_render_commit_deploy",
            "_trigger_render_commit_deploy_unlocked",
        }
    ]
    module = ast.Module(
        body=[
            ast.ImportFrom(
                module="__future__",
                names=[ast.alias(name="annotations")],
                level=0,
            ),
            *functions,
        ],
        type_ignores=[],
    )
    namespace = {
        "aiohttp": FakeAiohttp(session),
        "asyncio": asyncio,
        "RENDER_DEPLOY_LOCK": asyncio.Lock(),
        "db_pool": pool or FakePool(),
        "json": json,
        "re": re,
        "quote": __import__("urllib.parse", fromlist=["quote"]).quote,
        "RENDER_API_KEY": "test-key",
    }
    exec(compile(ast.fix_missing_locations(module), str(source_path), "exec"), namespace)
    return namespace["trigger_render_commit_deploy"]


def deploy(commit_sha, status="live"):
    return {
        "deploy": {"status": status, "commit": {"id": commit_sha}},
        "cursor": "cursor-" + commit_sha[:8],
    }


class RenderCommitPinningTests(unittest.IsolatedAsyncioTestCase):
    async def test_postgres_advisory_lock_is_acquired_and_released(self):
        session = FakeSession([
            FakeResponse(payload={"autoDeployTrigger": "off"}),
            FakeResponse(payload=[deploy(SHA)]),
        ])
        pool = FakePool()
        trigger = load_trigger(session, pool)

        await trigger("srv-test", SHA)

        self.assertEqual(len(pool.connection.fetchval_calls), 1)
        self.assertIn("pg_try_advisory_xact_lock", pool.connection.fetchval_calls[0][0])
        self.assertEqual(pool.connection.transaction_started, 1)
        self.assertEqual(pool.connection.transaction_finished, 1)
        self.assertFalse(pool.connection.transaction_error)
        self.assertEqual(
            pool.connection.fetchval_calls[0][1],
            ("grox:render-deploy:srv-test",),
        )

    async def test_postgres_advisory_lock_is_released_when_render_lookup_fails(self):
        session = FakeSession([
            FakeResponse(payload={"autoDeployTrigger": "off"}),
            FakeResponse(status=503, payload={"error": "temporary"}),
        ], post_response=FakeResponse(payload=deploy(SHA, status="created")))
        pool = FakePool()
        trigger = load_trigger(session, pool)

        with self.assertRaisesRegex(RuntimeError, "duplicate"):
            await trigger("srv-test", SHA)

        self.assertEqual(len(pool.connection.fetchval_calls), 1)
        self.assertIn("pg_try_advisory_xact_lock", pool.connection.fetchval_calls[0][0])
        self.assertEqual(pool.connection.transaction_started, 1)
        self.assertEqual(pool.connection.transaction_finished, 1)
        self.assertTrue(pool.connection.transaction_error)
        self.assertEqual(session.post_calls, [])

    async def test_busy_cross_process_lock_fails_closed_without_render_requests(self):
        session = FakeSession([])
        pool = FakePool()
        pool.connection.lock_acquired = False
        trigger = load_trigger(session, pool)

        with self.assertRaisesRegex(RuntimeError, "already reconciling"):
            await trigger("srv-test", SHA)

        self.assertEqual(len(pool.connection.fetchval_calls), 1)
        self.assertEqual(pool.connection.transaction_started, 1)
        self.assertEqual(pool.connection.transaction_finished, 1)
        self.assertTrue(pool.connection.transaction_error)
        self.assertEqual(session.get_calls, [])
        self.assertEqual(session.post_calls, [])

    async def test_missing_database_blocks_render_deploy(self):
        session = FakeSession([])
        trigger = load_trigger(session, pool=None)
        trigger.__globals__["db_pool"] = None

        with self.assertRaisesRegex(RuntimeError, "PostgreSQL is required"):
            await trigger("srv-test", SHA)

        self.assertEqual(session.get_calls, [])
        self.assertEqual(session.post_calls, [])

    async def test_existing_exact_commit_is_reused_without_duplicate_deploy(self):
        session = FakeSession([
            FakeResponse(payload={"autoDeployTrigger": "off"}),
            FakeResponse(payload=[deploy(SHA)]),
        ])
        trigger = load_trigger(session)

        result = await trigger("srv-test", SHA)

        self.assertEqual(result["commit"]["id"], SHA)
        self.assertEqual(session.post_calls, [])
        self.assertEqual(len(session.get_calls), 2)

    async def test_existing_exact_commit_on_second_page_is_reused(self):
        first_page = [
            deploy((hex(index + 1)[2:] * 40)[:40])
            for index in range(100)
        ]
        # Make every first-page commit a valid, distinct 40-character SHA.
        first_page = [
            {"deploy": {"status": "live", "commit": {"id": f"{index:040x}"}},
             "cursor": f"cursor-{index}"}
            for index in range(100)
        ]
        second_page = [deploy(SHA)]
        session = FakeSession([
            FakeResponse(payload={"autoDeployTrigger": "off"}),
            FakeResponse(payload=first_page),
            FakeResponse(payload=second_page),
        ])
        trigger = load_trigger(session)

        result = await trigger("srv-test", SHA)

        self.assertEqual(result["commit"]["id"], SHA)
        self.assertEqual(session.post_calls, [])
        self.assertEqual(session.get_calls[1][1]["params"], {"limit": 100})
        self.assertEqual(
            session.get_calls[2][1]["params"],
            {"limit": 100, "cursor": "cursor-99"},
        )

    async def test_incomplete_render_deploy_history_blocks_new_post(self):
        pages = []
        for page in range(5):
            pages.append([
                {"deploy": {"status": "live", "commit": {"id": f"{index + page * 100:040x}"}},
                 "cursor": f"page-{page}-cursor-{index}"}
                for index in range(100)
            ])
        session = FakeSession(
            [FakeResponse(payload={"autoDeployTrigger": "off"})]
            + [FakeResponse(payload=page) for page in pages],
            post_response=FakeResponse(payload=deploy(SHA, status="created")),
        )
        trigger = load_trigger(session)

        with self.assertRaisesRegex(RuntimeError, "bounded reconciliation window"):
            await trigger("srv-test", SHA)

        self.assertEqual(session.post_calls, [])
        self.assertEqual(len(session.get_calls), 6)

    async def test_missing_render_deploy_cursor_blocks_new_post(self):
        malformed = [{"deploy": {"status": "live", "commit": {"id": "b" * 40}}}]
        session = FakeSession(
            [
                FakeResponse(payload={"autoDeployTrigger": "off"}),
                FakeResponse(payload=malformed),
            ],
            post_response=FakeResponse(payload=deploy(SHA, status="created")),
        )
        trigger = load_trigger(session)

        with self.assertRaisesRegex(RuntimeError, "pagination cursor"):
            await trigger("srv-test", SHA)

        self.assertEqual(session.post_calls, [])

    async def test_missing_exact_commit_triggers_specific_sha(self):
        session = FakeSession(
            [
                FakeResponse(payload={"autoDeployTrigger": "off"}),
                FakeResponse(payload=[deploy("b" * 40)]),
            ],
            post_response=FakeResponse(payload=deploy(SHA, status="created")),
        )
        trigger = load_trigger(session)

        result = await trigger("srv-test", SHA)

        self.assertEqual(result["commit"]["id"], SHA)
        self.assertEqual(len(session.post_calls), 1)
        self.assertEqual(
            session.post_calls[0][1]["json"],
            {"commitId": SHA},
        )
        self.assertTrue(session.post_calls[0][0].endswith("/srv-test/deploys"))

    async def test_ambiguous_post_is_reconciled_without_second_post(self):
        session = FakeSession(
            [
                FakeResponse(payload={"autoDeployTrigger": "off"}),
                FakeResponse(payload=[]),
                FakeResponse(payload=[deploy(SHA, status="build_in_progress")]),
            ],
            post_response=FakeResponse(status=503, payload={"error": "temporary"}),
        )
        trigger = load_trigger(session)

        result = await trigger("srv-test", SHA)

        self.assertEqual(result["commit"]["id"], SHA)
        self.assertEqual(len(session.post_calls), 1)
        self.assertEqual(len(session.get_calls), 3)

    async def test_enabled_autodeploy_is_disabled_and_verified_before_deploy(self):
        session = FakeSession(
            [
                FakeResponse(payload={"autoDeployTrigger": "commit"}),
                FakeResponse(payload=[deploy(SHA)]),
            ],
            patch_response=FakeResponse(payload={"autoDeployTrigger": "off"}),
        )
        trigger = load_trigger(session)

        result = await trigger("srv-test", SHA)

        self.assertEqual(result["commit"]["id"], SHA)
        self.assertEqual(len(session.patch_calls), 1)
        self.assertEqual(
            session.patch_calls[0][1]["json"],
            {"autoDeployTrigger": "off"},
        )
        self.assertEqual(session.post_calls, [])

    async def test_failed_initial_deploy_lookup_blocks_new_post(self):
        session = FakeSession([
            FakeResponse(payload={"autoDeployTrigger": "off"}),
            FakeResponse(status=503, payload={"error": "temporary"}),
        ], post_response=FakeResponse(payload=deploy(SHA, status="created")))
        trigger = load_trigger(session)

        with self.assertRaisesRegex(RuntimeError, "duplicate"):
            await trigger("srv-test", SHA)

        self.assertEqual(session.post_calls, [])

    async def test_malformed_initial_deploy_lookup_blocks_new_post(self):
        session = FakeSession([
            FakeResponse(payload={"autoDeployTrigger": "off"}),
            FakeResponse(payload={"unexpected": "shape"}),
        ], post_response=FakeResponse(payload=deploy(SHA, status="created")))
        trigger = load_trigger(session)

        with self.assertRaisesRegex(RuntimeError, "invalid payload"):
            await trigger("srv-test", SHA)

        self.assertEqual(session.post_calls, [])

    async def test_null_nested_deploy_lookup_blocks_new_post(self):
        session = FakeSession([
            FakeResponse(payload={"autoDeployTrigger": "off"}),
            FakeResponse(payload={"deploy": None}),
        ], post_response=FakeResponse(payload=deploy(SHA, status="created")))
        trigger = load_trigger(session)

        with self.assertRaisesRegex(RuntimeError, "valid deployment status or commit object"):
            await trigger("srv-test", SHA)

        self.assertEqual(session.post_calls, [])

    async def test_concurrent_requests_for_same_commit_are_serialized(self):
        session = FakeSession([
            FakeResponse(payload={"autoDeployTrigger": "off"}),
            FakeResponse(payload=[]),
            FakeResponse(payload={"autoDeployTrigger": "off"}),
            FakeResponse(payload=[deploy(SHA, status="created")]),
        ], post_response=FakeResponse(payload=deploy(SHA, status="created")))
        trigger = load_trigger(session)

        first, second = await asyncio.gather(
            trigger("srv-test", SHA),
            trigger("srv-test", SHA),
        )

        self.assertEqual(first["commit"]["id"], SHA)
        self.assertEqual(second["commit"]["id"], SHA)
        self.assertEqual(len(session.post_calls), 1)

    async def test_unknown_render_deploy_status_blocks_new_post(self):
        session = FakeSession([
            FakeResponse(payload={"autoDeployTrigger": "off"}),
            FakeResponse(payload=[deploy(SHA, status="mystery_state")]),
        ], post_response=FakeResponse(payload=deploy(SHA, status="created")))
        trigger = load_trigger(session)

        with self.assertRaisesRegex(RuntimeError, "valid deployment status"):
            await trigger("srv-test", SHA)

        self.assertEqual(session.post_calls, [])

    async def test_queued_exact_commit_is_reused_without_duplicate_post(self):
        session = FakeSession([
            FakeResponse(payload={"autoDeployTrigger": "off"}),
            FakeResponse(payload=[deploy(SHA, status="queued")]),
        ])
        trigger = load_trigger(session)

        result = await trigger("srv-test", SHA)

        self.assertEqual(result["status"], "queued")
        self.assertEqual(session.post_calls, [])

    async def test_invalid_sha_fails_before_network(self):
        session = FakeSession([])
        trigger = load_trigger(session)

        with self.assertRaises(ValueError):
            await trigger("srv-test", "not-a-commit")

        self.assertEqual(session.get_calls, [])
        self.assertEqual(session.post_calls, [])


if __name__ == "__main__":
    unittest.main()
