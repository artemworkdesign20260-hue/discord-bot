import ast
import asyncio
from pathlib import Path
import re
import unittest


def load_analyze_requirements(responses):
    source_path = Path(__file__).resolve().parents[1] / "main.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "analyze_requirements"
    )
    module = ast.Module(body=[function], type_ignores=[])
    prompts = []

    async def groq_request(prompt, max_output_tokens, return_metadata):
        prompts.append(prompt)
        return responses.pop(0)

    namespace = {
        "groq_request": groq_request,
        "re": re,
        "GITHUB_TOKEN": "configured-for-test",
    }
    exec(compile(ast.fix_missing_locations(module), str(source_path), "exec"), namespace)
    return namespace["analyze_requirements"], prompts


class RequirementsContinuationContextTests(unittest.TestCase):
    def test_continuation_keeps_early_and_late_client_requirements(self):
        early_requirement = "EARLY_PERMISSION_REQUIREMENT_91A7"
        late_requirement = "LATE_COMMAND_REQUIREMENT_42B9"
        conversation = (
            early_requirement + " "
            + ("context " * 900)
            + late_requirement
        )
        analyze, prompts = load_analyze_requirements([
            {
                "content": "READY: YES\nQUESTION:\nFINAL_TZ:\nPartial specification",
                "finish_reason": "length",
            },
            {
                "content": " with all requirements preserved",
                "finish_reason": "stop",
            },
        ])

        result = asyncio.run(analyze(conversation))

        self.assertEqual(len(prompts), 2)
        self.assertIn(early_requirement, prompts[1])
        self.assertIn(late_requirement, prompts[1])
        self.assertIn("Partial specification", prompts[1])
        self.assertTrue(result["ready"])
        self.assertIn("Partial specification", result["final_tz"])
        self.assertIn("all requirements preserved", result["final_tz"])


if __name__ == "__main__":
    unittest.main()
