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

    async def test_verification_pending_probe_excludes_manual_review_rows(self):
        connection_url = os.environ["GROX_TEST_DATABASE_URL"]
        connection = await asyncpg.connect(connection_url)
        suffix = uuid.uuid4().hex
        orders = f"grox_orders_probe_{suffix}"
        reservations = f"grox_reservations_probe_{suffix}"

        try:
            await connection.execute(
                f'CREATE TABLE public."{orders}" '
                "(order_id BIGINT PRIMARY KEY, status TEXT NOT NULL, payload JSONB NOT NULL)"
            )
            await connection.execute(
                f'CREATE TABLE public."{reservations}" '
                "(order_id BIGINT NOT NULL, bot_id TEXT)"
            )
            await connection.execute(
                f'INSERT INTO public."{orders}" (order_id, status, payload) VALUES '
                "(1, 'DEPLOYMENT_RECOVERED', '{}'::jsonb), "
                "(2, 'DEPLOYMENT_RECOVERED', "
                "jsonb_build_object('order_id', 2, 'discord_message_id', 20, "
                "'client_id', 30, 'client_name', 'test', 'thread_id', '40', "
                "'render_service_id', 'srv_test', "
                "'deployment_url', 'https://test.onrender.com'))"
            )
            await connection.execute(
                f'INSERT INTO public."{reservations}" (order_id, bot_id) VALUES (2, \'123456789\')'
            )

            pending_sql = f"""
                SELECT EXISTS (
                    SELECT 1
                    FROM public."{orders}" AS grox_orders
                    WHERE status = 'DEPLOYMENT_RECOVERED'
                      AND jsonb_typeof(payload) = 'object'
                      AND payload ?& ARRAY[
                          'order_id', 'discord_message_id', 'client_id', 'client_name'
                      ]
                      AND COALESCE(payload->>'thread_id', '') ~ '^[0-9]+

                      AND COALESCE(payload->>'render_service_id', '') <> ''
                      AND COALESCE(payload->>'deployment_url', '') LIKE 'https://%'
                      AND (
                          SELECT COUNT(*)
                          FROM public."{reservations}"
                          WHERE order_id = grox_orders.order_id
                      ) = 1
                      AND (
                          SELECT MIN(bot_id)
                          FROM public."{reservations}"
                          WHERE order_id = grox_orders.order_id
                      ) ~ '^[0-9]+    unittest.main()

                )
            """
            self.assertTrue(await connection.fetchval(pending_sql))

            await connection.execute(f'DELETE FROM public."{orders}" WHERE order_id = 2')
            self.assertFalse(await connection.fetchval(pending_sql))
        finally:
            await connection.execute(f'DROP TABLE IF EXISTS public."{reservations}"')
            await connection.execute(f'DROP TABLE IF EXISTS public."{orders}"')
            await connection.close()


if __name__ == "__main__":
    unittest.main()


                      AND COALESCE(payload->>'render_service_id', '') <> ''
                      AND COALESCE(payload->>'deployment_url', '') LIKE 'https://%'
                      AND (
                          SELECT COUNT(*)
                          FROM public."{reservations}"
                          WHERE order_id = grox_orders.order_id
                      ) = 1
                      AND (
                          SELECT MIN(bot_id)
                          FROM public."{reservations}"
                          WHERE order_id = grox_orders.order_id
                      ) ~ '^[0-9]+

                )
            """
            self.assertTrue(await connection.fetchval(pending_sql))

            await connection.execute(f'DELETE FROM public."{orders}" WHERE order_id = 2')
            self.assertFalse(await connection.fetchval(pending_sql))
        finally:
            await connection.execute(f'DROP TABLE IF EXISTS public."{reservations}"')
            await connection.execute(f'DROP TABLE IF EXISTS public."{orders}"')
            await connection.close()


if __name__ == "__main__":
    unittest.main()


                )
            """
            self.assertTrue(await connection.fetchval(pending_sql))

            await connection.execute(f'DELETE FROM public."{orders}" WHERE order_id = 2')
            self.assertFalse(await connection.fetchval(pending_sql))
        finally:
            await connection.execute(f'DROP TABLE IF EXISTS public."{reservations}"')
            await connection.execute(f'DROP TABLE IF EXISTS public."{orders}"')
            await connection.close()


if __name__ == "__main__":
    unittest.main()
