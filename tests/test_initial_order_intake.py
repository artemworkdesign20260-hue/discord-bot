from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
import unittest


def load_initial_task_helper():
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "initial_task_from_trigger_message"
    )
    module = ast.Module(body=[function], type_ignores=[])
    namespace = {}
    exec(compile(ast.fix_missing_locations(module), str(source_path), "exec"), namespace)
    return namespace[function.name]


class InitialOrderIntakeTests(unittest.TestCase):
    def test_trigger_message_is_used_as_initial_task(self):
        helper = load_initial_task_helper()
        message = SimpleNamespace(content="Create a Discord bot with /ping")
        self.assertEqual(helper(message), "Create a Discord bot with /ping")

    def test_empty_trigger_message_requests_follow_up(self):
        helper = load_initial_task_helper()
        self.assertEqual(helper(SimpleNamespace(content="  ")), "")

    def test_missing_content_is_safe(self):
        helper = load_initial_task_helper()
        self.assertEqual(helper(SimpleNamespace()), "")


if __name__ == "__main__":
    unittest.main()
