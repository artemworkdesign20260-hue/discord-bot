import unittest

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
            if "Ти — незалежний старший Python/Discord code reviewer" in prompt:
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
        ])
        self.assertEqual(events, ["groq_plan", "gemini_code", "groq_review", "groq_review"])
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
        ])
        self.assertEqual(
            events,
            ["groq_plan", "gemini_code", "groq_review", "groq_review",
             "gemini_code", "groq_review", "groq_review"],
        )
        self.assertEqual(len(prompts), 2)
        self.assertIn("Add a required permission check.", prompts[1])
        self.assertIn("main.py", files)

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


    async def test_real_validator_rejection_returns_feedback_to_gemini(self):
        from test_generated_project_validation import (
            VALID_DISCORD_MAIN,
            validate_generated_project,
        )

        generated_versions = [
            VALID_DISCORD_MAIN.replace(
                "    await start_health_server()",
                "    pass",
                1,
            ),
            VALID_DISCORD_MAIN,
        ]
        gemini_prompts = []
        review_calls = []
        version_index = 0

        async def groq_plan(prompt, max_output_tokens, return_metadata):
            import json
            return {"content": json.dumps(PLAN, ensure_ascii=False)}

        async def gemini_request(prompt, max_output_tokens, return_metadata):
            nonlocal version_index
            gemini_prompts.append(prompt)
            source = generated_versions[version_index]
            version_index += 1
            return {"content": source, "finish_reason": "STOP"}

        async def reviewer(**kwargs):
            review_calls.append(kwargs)
            return {"approved": True, "issues": []}

        files = await generate_discord_project(
            client_task="Створи Discord-бота з командою /ping.",
            groq_request=groq_plan,
            planning_request=groq_plan,
            validate_project=validate_generated_project,
            bot2=False,
            special_requirements="",
            max_task_length=5000,
            code_request=gemini_request,
            review_request=reviewer,
        )

        self.assertEqual(version_index, 2)
        self.assertEqual(len(gemini_prompts), 2)
        self.assertIn("async main() має запускати health server", gemini_prompts[1])
        self.assertEqual(len(review_calls), 1)
        self.assertEqual(files["main.py"].strip(), VALID_DISCORD_MAIN.strip())


if __name__ == "__main__":
    unittest.main()
