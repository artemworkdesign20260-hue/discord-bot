import asyncio
import unittest

from provider_request_lock import run_provider_request


class ProviderRequestLockTests(unittest.IsolatedAsyncioTestCase):
    async def test_zai_requests_can_run_concurrently(self):
        lock = asyncio.Lock()
        both_entered = asyncio.Event()
        active = 0

        async def fake_request():
            nonlocal active
            active += 1
            if active == 2:
                both_entered.set()
            await asyncio.wait_for(both_entered.wait(), timeout=1)
            active -= 1
            return "ok"

        results = await asyncio.gather(
            run_provider_request("zai", lock, fake_request),
            run_provider_request("zai", lock, fake_request),
        )
        self.assertEqual(results, ["ok", "ok"])

    async def test_groq_requests_remain_serialized(self):
        lock = asyncio.Lock()
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        second_started = asyncio.Event()

        async def first_request():
            first_started.set()
            await release_first.wait()
            return "first"

        async def second_request():
            second_started.set()
            return "second"

        first = asyncio.create_task(
            run_provider_request("groq", lock, first_request)
        )
        await first_started.wait()
        second = asyncio.create_task(
            run_provider_request("groq", lock, second_request)
        )
        await asyncio.sleep(0)
        self.assertFalse(second_started.is_set())

        release_first.set()
        self.assertEqual(await first, "first")
        self.assertEqual(await second, "second")
        self.assertTrue(second_started.is_set())


if __name__ == "__main__":
    unittest.main()
