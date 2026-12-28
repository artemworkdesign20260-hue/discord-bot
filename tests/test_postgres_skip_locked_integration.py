"""Real PostgreSQL regression coverage for SKIP LOCKED claim visibility."""

import os
import unittest
import uuid

try:
    import asyncpg
except ImportError:  # The integration dependency is optional for local unit runs.
    asyncpg = None


@unittest.skipUnless(
    asyncpg is not None and os.getenv("GROX_TEST_DATABASE_URL"),
    "requires asyncpg and GROX_TEST_DATABASE_URL",
)
class SkipLockedVisibilityIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_uncommitted_skip_locked_claim_remains_visible_to_pending_check(self):
        connection_url = os.environ["GROX_TEST_DATABASE_URL"]
        first = await asyncpg.connect(connection_url)
        second = await asyncpg.connect(connection_url)
        table = f"grox_skip_locked_probe_{uuid.uuid4().hex}"

        try:
            await first.execute(
                f'CREATE TABLE public."{table}" '
                "(id BIGINT PRIMARY KEY, status TEXT NOT NULL, claim_until_epoch NUMERIC)"
            )
            await first.execute(
                f'INSERT INTO public."{table}" (id, status) VALUES (1, \'INTERRUPTED\')'
            )

            await first.execute("BEGIN")
            claimed = await first.fetchrow(
                f'SELECT id FROM public."{table}" '
                "WHERE status = 'INTERRUPTED' "
                "AND COALESCE(claim_until_epoch, 0) <= EXTRACT(EPOCH FROM NOW()) "
                "FOR UPDATE SKIP LOCKED"
            )
            self.assertEqual(claimed["id"], 1)
            await first.execute(
                f'UPDATE public."{table}" '
                "SET claim_until_epoch = EXTRACT(EPOCH FROM NOW()) + 120 WHERE id = 1"
            )

            skipped = await second.fetch(
                f'SELECT id FROM public."{table}" '
                "WHERE status = 'INTERRUPTED' "
                "AND COALESCE(claim_until_epoch, 0) <= EXTRACT(EPOCH FROM NOW()) "
                "FOR UPDATE SKIP LOCKED"
            )
            self.assertEqual(skipped, [])

            old_lease_only_probe = await second.fetchval(
                f'SELECT EXISTS (SELECT 1 FROM public."{table}" '
                "WHERE status = 'INTERRUPTED' "
                "AND claim_until_epoch > EXTRACT(EPOCH FROM NOW()))"
            )
            self.assertFalse(
                old_lease_only_probe,
                "An uncommitted claim lease is invisible to another transaction.",
            )

            pending = await second.fetchval(
                f'SELECT EXISTS (SELECT 1 FROM public."{table}" '
                "WHERE status = 'INTERRUPTED')"
            )
            self.assertTrue(
                pending,
                "The pending-work probe must see the row while its claim is uncommitted.",
            )

            await first.execute("ROLLBACK")
            retried = await second.fetchrow(
                f'SELECT id FROM public."{table}" '
                "WHERE status = 'INTERRUPTED' "
                "AND COALESCE(claim_until_epoch, 0) <= EXTRACT(EPOCH FROM NOW()) "
                "FOR UPDATE SKIP LOCKED"
            )
            self.assertIsNotNone(retried)
            self.assertEqual(retried["id"], 1)
        finally:
            if first.is_in_transaction():
                await first.execute("ROLLBACK")
            await first.execute(f'DROP TABLE IF EXISTS public."{table}"')
            await first.close()
            await second.close()


if __name__ == "__main__":
    unittest.main()
