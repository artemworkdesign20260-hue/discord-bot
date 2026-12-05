"""Regression tests for the generation -> QA -> publish safety boundary."""
import ast
from pathlib import Path
import unittest


MAIN_PATH = Path(__file__).resolve().parents[1] / "main.py"


def _function(tree, name):
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError("Function not found: " + name)


def _calls_with_line(function_node, name):
    return sorted(
        node.lineno
        for node in ast.walk(function_node)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == name
    )


class GenerationPipelineSafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = MAIN_PATH.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source, filename=str(MAIN_PATH))

    def test_generation_runs_repair_validation_before_returning_files(self):
        function = _function(self.tree, "generate_software_project")
        repair_lines = _calls_with_line(function, "repair_project_until_valid")
        self.assertEqual(len(repair_lines), 1)
        return_lines = [
            node.lineno
            for node in ast.walk(function)
            if isinstance(node, ast.Return)
            and isinstance(node.value, ast.Name)
            and node.value.id == "files"
        ]
        self.assertTrue(return_lines)
        self.assertLess(repair_lines[0], min(return_lines))

    def test_generation_precedes_github_and_render_side_effects(self):
        function = _function(self.tree, "build_and_deploy_software_bot")
        generation = _calls_with_line(function, "generate_software_project")
        github_writes = _calls_with_line(function, "github_upsert_file")
        render_creates = _calls_with_line(function, "deploy_project_to_render")
        self.assertEqual(len(generation), 1)
        self.assertTrue(github_writes)
        self.assertEqual(len(render_creates), 1)
        self.assertLess(generation[0], min(github_writes))
        self.assertLess(max(github_writes), render_creates[0])

    def test_groq_retry_handles_retry_after_server_errors_and_413_floor(self):
        function = _function(self.tree, "_groq_request_unlocked")
        source = ast.get_source_segment(self.source, function)
        self.assertIn('response.headers.get("Retry-After")', source)
        self.assertIn('retry-after:', source)
        self.assertIn(r'http\\s+5\\d{2}', source)
        self.assertIn("GROQ_MIN_COMPLETION_TOKENS", source)
        self.assertIn("reduced_413_this_attempt", source)

    def test_generation_failure_is_not_caught_before_publish(self):
        function = _function(self.tree, "build_and_deploy_software_bot")
        parents = {
            child: parent
            for parent in ast.walk(function)
            for child in ast.iter_child_nodes(parent)
        }
        generation_calls = [
            node for node in ast.walk(function)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "generate_software_project"
        ]
        self.assertEqual(len(generation_calls), 1)
        ancestor = parents.get(generation_calls[0])
        while ancestor is not None:
            self.assertFalse(
                isinstance(ancestor, ast.Try),
                "Generation errors must propagate instead of continuing to publish.",
            )
            ancestor = parents.get(ancestor)


if __name__ == "__main__":
    unittest.main()
