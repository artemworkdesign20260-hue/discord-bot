import ast
import unittest
from pathlib import Path

from dual_brain import review_generated_project
from project_generation import generate_discord_project


PLAN = {
    "summary": "A small Discord bot.",
    "features": ["Respond to commands"],
    "commands": ["/ping"],
    "data_and_state": [],
    "integrations": [],
    "constraints": ["No extra integrations"],
    "implementation_steps": ["Create the bot"],
    "acceptance_criteria": ["/ping responds"],
}


class GenerationPipelineTests(unittest.IsolatedAsyncioTestCase):
    def test_production_entrypoint_wires_gemini_groq_review_and_validator(self):
        source = Path(__file__).resolve().parents[1].joinpath("main.py").read_text(
            encoding="utf-8"
        )
        tree = ast.parse(source, filename="main.py")
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "generate_software_project"
        )
        call = next(
            node for node in ast.walk(function)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "generate_discord_project"
        )
        keywords = {item.arg: item.value for item in call.keywords}
        self.assertIn("code_request", keywords)
        self.assertIsInstance(keywords["code_request"], ast.Name)
        self.assertEqual(keywords["code_request"].id, "gemini_code_request")
        self.assertIn("review_request", keywords)
        self.assertIsInstance(keywords["review_request"], ast.Name)
        self.assertEqual(keywords["review_request"].id, "groq_code_review")
        self.assertIn("validate_project", keywords)
        self.assertIsInstance(keywords["validate_project"], ast.Name)
        self.assertEqual(keywords["validate_project"].id, "validate_generated_project")

    async def _run_pipeline(self, reviewer_responses):
        events = []
        gemini_prompts = []
        review_index = 0

        async def groq_request(prompt, max_output_tokens, return_metadata):
            nonlocal review_index
            if "Ти — технічний архітектор" in prompt:
                events.append("groq_plan")
                import json
                return {"content": json.dumps(PLAN, ensure_ascii=False)}
            if ("Ти — незалежний старший Python/Discord code reviewer" in prompt
                    or "reviewer інтеграції" in prompt):
                events.append("groq_review")
                response = reviewer_responses[review_index]
                review_index += 1
                return {"content": response}
            raise AssertionError("Groq отримав неочікуваний запит; він не повинен писати код.")

        async def gemini_request(prompt, max_output_tokens, return_metadata):
            events.append("gemini_code")
            gemini_prompts.append(prompt)
            return {"content": "import discord\n", "finish_reason": "STOP"}

        async def review_request(**kwargs):
            return await review_generated_project(
                **kwargs,
                groq_request=groq_request,
            )

        files = await generate_discord_project(
            client_task="Створи простого Discord-бота з командою /ping.",
            groq_request=groq_request,
            planning_request=groq_request,
            validate_project=lambda files, bot2, require_discord: [],
            bot2=False,
            special_requirements="",
            max_task_length=5000,
            code_request=gemini_request,
            review_request=review_request,
        )
        return files, events, gemini_prompts

    async def test_groq_plans_gemini_writes_and_groq_reviews_in_order(self):
        files, events, prompts = await self._run_pipeline([
            '{"approved": true, "issues": []}',
            '{"approved": true, "issues": []}',
            '{"approved": true, "issues": []}',
        ])
        self.assertEqual(events, ["groq_plan", "gemini_code", "groq_review", "groq_review", "groq_review"])
        self.assertEqual(len(prompts), 1)
        self.assertIn("ПЛАН РЕАЛІЗАЦІЇ", prompts[0])
        self.assertEqual(files["main.py"], "import discord")
        self.assertIn("discord.py==2.7.1", files["requirements.txt"])
        self.assertIn("README.md", files)
        self.assertIn(".gitignore", files)

    async def test_groq_rejection_is_sent_back_to_gemini_before_approval(self):
        files, events, prompts = await self._run_pipeline([
            '{"approved": false, "issues": ["Add a required permission check."]}',
            '{"approved": true, "issues": []}',
            '{"approved": true, "issues": []}',
            '{"approved": true, "issues": []}',
            '{"approved": true, "issues": []}',
        ])
        self.assertEqual(
            events,
            ["groq_plan", "gemini_code", "groq_review", "groq_review",
             "gemini_code", "groq_review", "groq_review", "groq_review"],
        )
        self.assertEqual(len(prompts), 2)
        self.assertIn("Add a required permission check.", prompts[1])
        self.assertIn("main.py", files)

    async def test_validator_error_overflow_fails_closed_without_truncating(self):
        gemini_calls = []
        review_calls = []

        async def groq_plan(prompt, max_output_tokens, return_metadata):
            import json
            return {"content": json.dumps(PLAN, ensure_ascii=False)}

        async def gemini_request(prompt, max_output_tokens, return_metadata):
            gemini_calls.append(prompt)
            return {"content": "import discord\n", "finish_reason": "STOP"}

        def validator(files, bot2, require_discord):
            return [f"validation_issue_{index}" for index in range(21)]

        async def reviewer(**kwargs):
            review_calls.append(kwargs)
            return {"approved": True, "issues": []}

        with self.assertRaisesRegex(RuntimeError, "понад 20 проблем"):
            await generate_discord_project(
                client_task="Створи Discord-бота.",
                groq_request=groq_plan,
                planning_request=groq_plan,
                validate_project=validator,
                bot2=False,
                special_requirements="",
                max_task_length=5000,
                code_request=gemini_request,
                review_request=reviewer,
            )

        self.assertEqual(len(gemini_calls), 1)
        self.assertEqual(review_calls, [])

    async def test_validator_rejection_blocks_groq_review_until_gemini_fixes_code(self):
        validation_calls = []
        gemini_prompts = []
        review_calls = []

        async def groq_plan(prompt, max_output_tokens, return_metadata):
            import json
            return {"content": json.dumps(PLAN, ensure_ascii=False)}

        async def gemini_request(prompt, max_output_tokens, return_metadata):
            gemini_prompts.append(prompt)
            return {"content": "import discord\n", "finish_reason": "STOP"}

        def validator(files, bot2, require_discord):
            validation_calls.append(files["main.py"])
            if len(validation_calls) == 1:
                return ["missing required Discord startup handler"]
            return []

        async def reviewer(**kwargs):
            review_calls.append(kwargs)
            return {"approved": True, "issues": []}

        files = await generate_discord_project(
            client_task="Створи простого Discord-бота з командою /ping.",
            groq_request=groq_plan,
            planning_request=groq_plan,
            validate_project=validator,
            bot2=False,
            special_requirements="",
            max_task_length=5000,
            code_request=gemini_request,
            review_request=reviewer,
        )

        self.assertEqual(len(validation_calls), 2)
        self.assertEqual(len(gemini_prompts), 2)
        self.assertIn("missing required Discord startup handler", gemini_prompts[1])
        self.assertEqual(len(review_calls), 1)
        self.assertEqual(files["main.py"], "import discord")


if __name__ == "__main__":
    unittest.main()
