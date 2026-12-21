import ast
import asyncio
from pathlib import Path
import unittest


def load_retry_runner(namespace):
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "run_render_startup_recovery_with_retries"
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


class FakeAsyncio:
    CancelledError = asyncio.CancelledError

    def __init__(self):
        self.delays = []

    async def sleep(self, delay):
        self.delays.append(delay)


class RenderStartupRecoveryRetryTests(unittest.IsolatedAsyncioTestCase):
    def make_runner(self, results):
        fake_asyncio = FakeAsyncio()
        calls = []

        async def recover():
            calls.append(True)
            result = results.pop(0)
            if isinstance(result, BaseException):
                raise result
            return result

        namespace = {
            "asyncio": fake_asyncio,
            "RENDER_STARTUP_RECOVERY_MAX_ATTEMPTS": 3,
            "RENDER_STARTUP_RECOVERY_RETRY_DELAYS": (60, 300),
            "recover_unlinked_render_services": recover,
        }
        return load_retry_runner(namespace), calls, fake_asyncio

    async def test_stops_when_all_unlinked_services_are_recovered(self):
        runner, calls, fake_asyncio = self.make_runner([False])

        await runner()

        self.assertEqual(len(calls), 1)
        self.assertEqual(fake_asyncio.delays, [])

    async def test_retries_temporary_missing_services_with_bounded_delays(self):
        runner, calls, fake_asyncio = self.make_runner([True, True, False])

        await runner()

        self.assertEqual(len(calls), 3)
        self.assertEqual(fake_asyncio.delays, [60, 300])

    async def test_retries_transient_api_exception(self):
        runner, calls, fake_asyncio = self.make_runner([
            RuntimeError("Render API temporarily unavailable"),
            False,
        ])

        await runner()

        self.assertEqual(len(calls), 2)
        self.assertEqual(fake_asyncio.delays, [60])

    async def test_stops_after_maximum_attempts(self):
        runner, calls, fake_asyncio = self.make_runner([True, True, True])

        await runner()

        self.assertEqual(len(calls), 3)
        self.assertEqual(fake_asyncio.delays, [60, 300])

    async def test_cancellation_propagates_without_further_retries(self):
        runner, calls, fake_asyncio = self.make_runner([asyncio.CancelledError()])

        with self.assertRaises(asyncio.CancelledError):
            await runner()

        self.assertEqual(len(calls), 1)
        self.assertEqual(fake_asyncio.delays, [])


if __name__ == "__main__":
    unittest.main()
