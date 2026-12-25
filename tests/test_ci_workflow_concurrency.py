"""Regression tests for GitHub Actions concurrency isolation."""

import re
import unittest
from pathlib import Path


class CIWorkflowConcurrencyTests(unittest.TestCase):
    def test_push_and_pull_request_events_use_separate_concurrency_lanes(self):
        workflow_paths = (
            ".github/workflows/generated-project-tests.yml",
            ".github/workflows/python-syntax.yml",
            ".github/workflows/postgres-order-leases.yml",
        )
        for workflow_path in workflow_paths:
            with self.subTest(workflow=workflow_path):
                source = Path(workflow_path).read_text(encoding="utf-8")
                match = re.search(
                    r"(?ms)^concurrency:\\s*\\n(?P<body>(?:^[ \\t].*\\n?)*)",
                    source,
                )
                self.assertIsNotNone(match, "workflow must define concurrency")
                body = match.group("body")
                group = re.search(r"(?m)^\\s+group:\\s*(.+)$", body)
                self.assertIsNotNone(group, "workflow must define a concurrency group")
                self.assertIn(
                    "github.event_name",
                    group.group(1),
                    "push and pull_request runs must not cancel each other",
                )
                self.assertRegex(
                    body,
                    r"(?m)^\\s+cancel-in-progress:\\s*true\\s*$",
                )


if __name__ == "__main__":
    unittest.main()
