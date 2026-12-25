import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = (
    ".github/workflows/generated-project-tests.yml",
    ".github/workflows/python-syntax.yml",
    ".github/workflows/postgres-order-leases.yml",
)


class CIConcurrencyGroupTests(unittest.TestCase):
    def test_push_and_pull_request_events_share_the_same_head_branch_lane(self):
        for relative_path in WORKFLOWS:
            with self.subTest(workflow=relative_path):
                source = (ROOT / relative_path).read_text(encoding="utf-8")
                match = re.search(r"(?m)^  group: (.+)$", source)
                self.assertIsNotNone(match, "workflow must define a concurrency group")
                group = match.group(1)
                self.assertIn(
                    "github.event.pull_request.head.repo.full_name || github.repository",
                    group,
                )
                self.assertIn(
                    "github.event.pull_request.head.ref || github.ref_name",
                    group,
                )
                self.assertNotIn("github.event_name", group)

    def test_workflow_runs_are_not_cancelled_mid_validation(self):
        for relative_path in WORKFLOWS:
            with self.subTest(workflow=relative_path):
                source = (ROOT / relative_path).read_text(encoding="utf-8")
                self.assertRegex(source, r"(?m)^  cancel-in-progress: false$")


if __name__ == "__main__":
    unittest.main()
