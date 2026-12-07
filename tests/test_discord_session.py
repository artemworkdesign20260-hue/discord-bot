import unittest
from discord_session import close_http_session

class FakeHTTP:
    def __init__(self): self.closed = False
    async def close(self): self.closed = True

class FakeClient:
    def __init__(self): self.http = FakeHTTP()

class DiscordSessionCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_closes_http_session_without_closing_client(self):
        client = FakeClient()
        self.assertTrue(await close_http_session(client))
        self.assertTrue(client.http.closed)

    async def test_missing_http_session_is_safe(self):
        self.assertFalse(await close_http_session(object()))

    async def test_close_failure_is_contained(self):
        class BrokenHTTP:
            async def close(self): raise RuntimeError("close failed")
        class BrokenClient: http = BrokenHTTP()
        self.assertFalse(await close_http_session(BrokenClient()))

if __name__ == "__main__": unittest.main()
