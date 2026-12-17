import asyncio
import unittest

from discord_token_flow import PendingDiscordTokenRequests, normalize_submitted_token


class NormalizeSubmittedTokenTests(unittest.TestCase):
    def test_trims_outer_whitespace(self):
        token = "A" * 60
        self.assertEqual(normalize_submitted_token(f"  {token}  "), token)

    def test_rejects_empty_short_long_and_internal_whitespace(self):
        self.assertIsNone(normalize_submitted_token(""))
        self.assertIsNone(normalize_submitted_token("short"))
        self.assertIsNone(normalize_submitted_token("A" * 101))
        self.assertIsNone(normalize_submitted_token("A" * 30 + " " + "B" * 30))
        self.assertIsNone(normalize_submitted_token(None))


class PendingDiscordTokenRequestsTests(unittest.IsolatedAsyncioTestCase):
    async def test_resolves_token_for_only_matching_order(self):
        requests = PendingDiscordTokenRequests()
        requests.begin(1001)
        self.assertTrue(requests.is_pending(1001))
        self.assertFalse(requests.is_pending(1002))
        self.assertFalse(requests.resolve(1002, "secret", "12345678901234567"))
        self.assertTrue(requests.resolve(1001, "secret", "12345678901234567"))
        self.assertEqual(await requests.wait(1001, 1), ("secret", "12345678901234567"))
        self.assertFalse(requests.is_pending(1001))

    async def test_duplicate_request_for_same_order_is_rejected(self):
        requests = PendingDiscordTokenRequests()
        requests.begin(1001)
        with self.assertRaises(RuntimeError):
            requests.begin(1001)
        requests.cancel(1001)
        self.assertFalse(requests.is_pending(1001))

    async def test_timeout_removes_pending_request(self):
        requests = PendingDiscordTokenRequests()
        requests.begin(1001)
        with self.assertRaises(asyncio.TimeoutError):
            await requests.wait(1001, 0.001)
        self.assertFalse(requests.is_pending(1001))

    async def test_cannot_resolve_after_request_is_cancelled(self):
        requests = PendingDiscordTokenRequests()
        requests.begin(1001)
        requests.cancel(1001)
        self.assertFalse(requests.resolve(1001, "secret", "12345678901234567"))


if __name__ == "__main__":
    unittest.main()
