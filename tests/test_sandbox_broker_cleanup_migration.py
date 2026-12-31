import re
import unittest
from pathlib import Path


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "20261220f_sandbox_broker_supervisor_cleanup_claim.sql"
)


class SandboxBrokerCleanupMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = MIGRATION.read_text(encoding="utf-8")

    def test_cleanup_functions_are_defined_once(self):
        expected = {
            "sandbox_broker_claim_cleanup": 1,
            "sandbox_broker_heartbeat_cleanup": 1,
            "sandbox_broker_schedule_cleanup_retry": 1,
        }
        for function_name, count in expected.items():
            with self.subTest(function=function_name):
                self.assertEqual(
                    len(re.findall(
                        rf"CREATE OR REPLACE FUNCTION public\\.{function_name}\\s*\\(",
                        self.sql,
                    )),
                    count,
                )

    def test_all_dollar_quoted_blocks_are_balanced(self):
        tags = re.findall(r"\\$[A-Za-z_][A-Za-z0-9_]*\\$", self.sql)
        counts = {tag: tags.count(tag) for tag in set(tags)}
        self.assertTrue(counts)
        self.assertTrue(all(count == 2 for count in counts.values()), counts)

    def test_migration_fails_before_mutation_without_broker_prerequisites(self):
        preflight = self.sql.split("$preflight$", 2)
        self.assertEqual(len(preflight), 3)
        self.assertLess(
            self.sql.index("DO $preflight$"),
            self.sql.index("ALTER TABLE public.sandbox_broker_jobs"),
        )
        self.assertIn("sandbox_broker_api", preflight[1])
        self.assertIn("sandbox_broker_worker", preflight[1])
        self.assertIn("sandbox_broker_supervisor", preflight[1])
        self.assertIn("to_regclass('public.sandbox_broker_jobs')", preflight[1])


if __name__ == "__main__":
    unittest.main()
