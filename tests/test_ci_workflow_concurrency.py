"""Regression tests for GitHub Actions concurrency isolation.

The workflows intentionally share a lane for push and pull_request events
from the same head branch. cancel-in-progress remains false so an active
validation run is not interrupted by a newer commit.
"""

import re
import unittest
from pathlib import Path


class CIWorkflowConcurrencyTests(unittest.TestCase):
    def test_push_and_pull_request_events_share_the_same_head_branch_lane(self):
        workflow_paths = (
            ".github/workflows/generated-project-tests.yml",
            ".github/workflows/python-syntax.yml",
            ".github/workflows/postgres-order-leases.yml",
        )
        for workflow_path in workflow_paths:
            with self.subTest(workflow=workflow_path):
                source = Path(workflow_path).read_text(encoding="utf-8")
                match = re.search(
                    r"(?ms)^concurrency:\\n(?P<body>(?:^[ \\t]+.*\\n?)*)",
                    source,
                )
                self.assertIsNotNone(match, "workflow must define concurrency")
                body = match.group("body")
                group = re.search(r"(?m)^\\s+group:\\s*(.+)$", body)
                self.assertIsNotNone(group, "workflow must define a concurrency group")
                self.assertIn(
                    "github.event.pull_request.head.repo.full_name || github.repository",
                    group.group(1),
                )
                self.assertIn(
                    "github.event.pull_request.head.ref || github.ref_name",
                    group.group(1),
                )
                self.assertNotIn("github.event_name", group.group(1))
                self.assertRegex(
                    body,
                    r"(?m)^\\s+cancel-in-progress:\\s*false\\s*$",
                )


if __name__ == "__main__":
    unittest.main()
