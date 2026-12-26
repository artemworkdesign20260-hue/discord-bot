"""Policy tests for safe Discord-token re-entry during order recovery."""

import ast
from pathlib import Path
import unittest


SOURCE = Path(__file__).resolve().parents[1] / "main.py"


def load_policy():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "resume_order_can_reenter_discord_token"
    )
    module = ast.fix_missing_locations(ast.Module(body=[function], type_ignores=[]))
    namespace = {}
    exec(compile(module, str(SOURCE), "exec"), namespace)
    return namespace[function.name]


class ResumeOrderTokenReentryPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.policy = load_policy()

    def test_allows_only_interrupted_token_input_without_provider_operations(self):
        self.assertTrue(
            self.policy(
                "INTERRUPTED",
                {"error_stage": "discord_token_input"},
                0,
            )
        )

    def test_rejects_any_existing_provider_operation(self):
        for count in (1, 2, 100):
            with self.subTest(operation_count=count):
                self.assertFalse(
                    self.policy(
                        "INTERRUPTED",
                        {"error_stage": "discord_token_input"},
                        count,
                    )
                )

    def test_rejects_non_interrupted_status(self):
        for status in ("WAITING_TZ", "IN_PROGRESS", "DEPLOYMENT_RECOVERED", "COMPLETED", "ERROR"):
            with self.subTest(status=status):
                self.assertFalse(
                    self.policy(
                        status,
                        {"error_stage": "discord_token_input"},
                        0,
                    )
                )

    def test_rejects_other_error_stages_and_malformed_payloads(self):
        for payload in (
            {"error_stage": "render_create_outcome_unknown"},
            {},
            None,
            "not-a-dict",
            [],
        ):
            with self.subTest(payload=payload):
                self.assertFalse(self.policy("INTERRUPTED", payload, 0))

    def test_rejects_boolean_and_non_integer_operation_counts(self):
        for count in (True, False, None, "0", 0.0, -1):
            with self.subTest(operation_count=count):
                self.assertFalse(
                    self.policy(
                        "INTERRUPTED",
                        {"error_stage": "discord_token_input"},
                        count,
                    )
                )


if __name__ == "__main__":
    unittest.main()
