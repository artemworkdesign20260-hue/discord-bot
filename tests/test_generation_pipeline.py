import unittest

from dual_brain import review_generated_project
from project_generation import generate_discord_project, _parse_technical_plan


PLAN = {
    "summary": "A small Discord bot.",
    "features": ["Respond to commands"],
    "commands": ["/ping"],
    "data_and_state": [],
    "integrations": [],
    "constraints": ["No extra integrations"],
    "implementation_steps": ["Create the bot"],
    "acceptance_criteria": ["/ping responds"],
    "acceptance_test_cases": [
        {
            "criterion_id": "AC-01",
            "criterion": "/ping responds",
            "testability": "AUTOMATED",
            "setup": "Create a fake Discord interaction.",
            "action": "Invoke the /ping callback.",
            "expected_effect": "No external side effect occurs.",
            "expected_response": "The interaction receives pong.",
            "negative_case": "A missing interaction context is rejected safely.",
        }
    ],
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
        self.assertIn("acceptance_test_cases", prompts[0])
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

    async def test_invalid_acceptance_plan_blocks_gemini_code_generation(self):
        import json
        events = []
        invalid_plan = dict(PLAN)
        invalid_plan.pop("acceptance_test_cases")

        async def groq_plan(prompt, max_output_tokens, return_metadata):
            events.append("groq_plan")
            return {"content": json.dumps(invalid_plan, ensure_ascii=False)}

        async def gemini_request(prompt, max_output_tokens, return_metadata):
            events.append("gemini_code")
            return {"content": "import discord\\n", "finish_reason": "STOP"}

        async def reviewer(**kwargs):
            events.append("groq_review")
            return {"approved": True, "issues": []}

        with self.assertRaisesRegex(RuntimeError, "некоректний технічний план"):
            await generate_discord_project(
                client_task="Створи Discord-бота з командою /ping.",
                groq_request=groq_plan,
                planning_request=groq_plan,
                validate_project=lambda files, bot2, require_discord: [],
                bot2=False,
                special_requirements="",
                max_task_length=5000,
                code_request=gemini_request,
                review_request=reviewer,
            )

        self.assertEqual(events, ["groq_plan"])

    async def test_truncated_groq_plan_blocks_gemini_code_generation(self):
        import json
        events = []

        async def groq_plan(prompt, max_output_tokens, return_metadata):
            events.append("groq_plan")
            return {
                "content": json.dumps(PLAN, ensure_ascii=False),
                "finish_reason": "length",
            }

        async def gemini_request(prompt, max_output_tokens, return_metadata):
            events.append("gemini_code")
            return {"content": "import discord\\n", "finish_reason": "STOP"}

        async def reviewer(**kwargs):
            events.append("groq_review")
            return {"approved": True, "issues": []}

        with self.assertRaisesRegex(RuntimeError, "обрізав технічний план"):
            await generate_discord_project(
                client_task="Створи Discord-бота з командою /ping.",
                groq_request=groq_plan,
                planning_request=groq_plan,
                validate_project=lambda files, bot2, require_discord: [],
                bot2=False,
                special_requirements="",
                max_task_length=5000,
                code_request=gemini_request,
                review_request=reviewer,
            )

        self.assertEqual(events, ["groq_plan"])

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



class TechnicalPlanStructuredAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.plan = {
            "summary": "A Discord bot with a ping command.",
            "features": ["Respond to ping"],
            "commands": ["/ping"],
            "data_and_state": [],
            "integrations": [],
            "constraints": ["No external network calls in tests"],
            "implementation_steps": ["Register the command"],
            "acceptance_criteria": ["/ping responds with pong"],
            "acceptance_test_cases": [
                {
                    "criterion_id": "AC-01",
                    "criterion": "/ping responds with pong",
                    "testability": "AUTOMATED",
                    "setup": "Create a fake interaction.",
                    "action": "Invoke the /ping callback.",
                    "expected_effect": "No external side effect occurs.",
                    "expected_response": "The interaction receives pong.",
                    "negative_case": "A missing interaction context is rejected safely.",
                }
            ],
        }

    def case(self, **overrides):
        value = {
            "criterion_id": "AC-01",
            "criterion": "/ping responds with pong",
            "testability": "AUTOMATED",
            "setup": "Create a fake interaction.",
            "action": "Invoke the /ping callback.",
            "expected_effect": "No external side effect occurs.",
            "expected_response": "The interaction receives pong.",
            "negative_case": "A missing interaction context is rejected safely.",
        }
        value.update(overrides)
        return value

    def parse(self):
        import json
        return json.loads(_parse_technical_plan(json.dumps(self.plan, ensure_ascii=False)))

    def test_duplicate_top_level_json_keys_are_rejected(self):
        raw = (
            '{"summary":"first","summary":"second",'
            '"features":[],"commands":[],"data_and_state":[],"integrations":[],'
            '"constraints":[],"implementation_steps":[],"acceptance_criteria":[]}'
        )
        with self.assertRaisesRegex(ValueError, "Повторюваний ключ JSON"):
            _parse_technical_plan(raw)

    def test_empty_acceptance_criteria_are_rejected(self):
        self.plan["acceptance_criteria"] = []
        self.plan["acceptance_test_cases"] = []
        with self.assertRaisesRegex(ValueError, "хоча б один критерій приймання"):
            self.parse()

    def test_duplicate_acceptance_criteria_are_rejected(self):
        self.plan["acceptance_criteria"].append(self.plan["acceptance_criteria"][0])
        with self.assertRaisesRegex(ValueError, "Повторюваний критерій"):
            self.parse()

    def test_duplicate_nested_json_keys_are_rejected(self):
        raw = (
            '{"summary":"ok","features":[],"commands":[],"data_and_state":[],'
            '"integrations":[],"constraints":[],"implementation_steps":[],'
            '"acceptance_criteria":[],"acceptance_test_cases":['
            '{"criterion_id":"AC-01","criterion":"x","criterion":"y"}]}'
        )
        with self.assertRaisesRegex(ValueError, "Повторюваний ключ JSON"):
            _parse_technical_plan(raw)

    def test_unknown_top_level_fields_are_rejected(self):
        self.plan["unreviewed_metadata"] = "must not be silently ignored"
        with self.assertRaisesRegex(ValueError, "Невідомі поля"):
            self.parse()

    def test_oversized_raw_plan_is_rejected_before_json_parsing(self):
        import json
        raw = json.dumps(self.plan)[:-1] + (" " * 20001) + "}"
        with self.assertRaisesRegex(ValueError, "вхідного розміру"):
            _parse_technical_plan(raw)

    def test_prose_wrapped_json_is_rejected(self):
        import json
        raw = "Here is the plan:\n" + json.dumps(self.plan) + "\nDone."
        with self.assertRaisesRegex(ValueError, "чистим JSON"):
            _parse_technical_plan(raw)

    def test_malformed_json_fence_is_rejected(self):
        import json
        raw = "```json\n" + json.dumps(self.plan)  # missing closing fence
        with self.assertRaisesRegex(ValueError, "огорожа JSON"):
            _parse_technical_plan(raw)

    def test_valid_json_fence_is_accepted(self):
        import json
        raw = "```json\n" + json.dumps(self.plan) + "\n```"
        self.assertEqual(json.loads(_parse_technical_plan(raw))["summary"], self.plan["summary"])

    def test_missing_structured_cases_are_rejected(self):
        del self.plan["acceptance_test_cases"]
        with self.assertRaisesRegex(ValueError, "не містить обов'язкових acceptance_test_cases"):
            self.parse()

    def test_valid_structured_case_is_normalized(self):
        self.plan["acceptance_test_cases"] = [self.case()]
        parsed = self.parse()
        self.assertEqual(len(parsed["acceptance_test_cases"]), 1)
        self.assertEqual(parsed["acceptance_test_cases"][0]["criterion_id"], "AC-01")
        self.assertEqual(parsed["acceptance_test_cases"][0]["testability"], "AUTOMATED")

    def test_manual_required_and_not_testable_are_explicit_statuses(self):
        for status in ("MANUAL_REQUIRED", "NOT_TESTABLE"):
            self.plan["acceptance_test_cases"] = [self.case(testability=status)]
            self.assertEqual(self.parse()["acceptance_test_cases"][0]["testability"], status)

    def test_duplicate_criterion_ids_are_rejected(self):
        self.plan["acceptance_test_cases"] = [self.case(), self.case(criterion=" /ping responds with pong ")]
        with self.assertRaisesRegex(ValueError, "Повторюваний criterion_id"):
            self.parse()

    def test_unknown_acceptance_criterion_is_rejected(self):
        self.plan["acceptance_test_cases"] = [self.case(criterion="An undeclared criterion")]
        with self.assertRaisesRegex(ValueError, "невідомий критерій"):
            self.parse()

    def test_explicitly_empty_case_list_does_not_bypass_criterion_coverage(self):
        self.plan["acceptance_test_cases"] = []
        with self.assertRaisesRegex(ValueError, "Не кожен критерій"):
            self.parse()

    def test_every_declared_criterion_must_have_exactly_one_case(self):
        self.plan["acceptance_criteria"].append("The bot starts successfully")
        self.plan["acceptance_test_cases"] = [self.case()]
        with self.assertRaisesRegex(ValueError, "Не кожен критерій"):
            self.parse()

    def test_duplicate_criterion_mapping_is_rejected(self):
        self.plan["acceptance_criteria"].append("The bot starts successfully")
        second = self.case(criterion_id="AC-02")
        self.plan["acceptance_test_cases"] = [self.case(), second]
        with self.assertRaisesRegex(ValueError, "лише один тестовий сценарій"):
            self.parse()

    def test_all_ten_canonical_criterion_ids_are_accepted(self):
        criteria = [f"criterion {index}" for index in range(1, 11)]
        self.plan["acceptance_criteria"] = criteria
        self.plan["acceptance_test_cases"] = [
            self.case(criterion_id=f"AC-{index:02d}", criterion=criterion)
            for index, criterion in enumerate(criteria, start=1)
        ]
        parsed = self.parse()
        self.assertEqual(
            [case["criterion_id"] for case in parsed["acceptance_test_cases"]],
            [f"AC-{index:02d}" for index in range(1, 11)],
        )

    def test_invalid_criterion_id_format_is_rejected(self):
        for invalid_id in ("case-one", "AC-1", "AC-00", "AC-11", "AC-001"):
            with self.subTest(criterion_id=invalid_id):
                self.plan["acceptance_test_cases"] = [
                    self.case(criterion_id=invalid_id)
                ]
                with self.assertRaisesRegex(ValueError, "форматі AC-01"):
                    self.parse()

    def test_unknown_testability_status_is_rejected(self):
        self.plan["acceptance_test_cases"] = [self.case(testability="PASSED")]
        with self.assertRaisesRegex(ValueError, "Невідомий статус"):
            self.parse()

    def test_missing_or_extra_case_fields_are_rejected(self):
        missing = self.case()
        del missing["negative_case"]
        self.plan["acceptance_test_cases"] = [missing]
        with self.assertRaisesRegex(ValueError, "структура"):
            self.parse()
        self.plan["acceptance_test_cases"] = [self.case(unreviewed="extra")]
        with self.assertRaisesRegex(ValueError, "структура"):
            self.parse()

    def test_empty_and_oversized_case_fields_are_rejected(self):
        self.plan["acceptance_test_cases"] = [self.case(action="  ")]
        with self.assertRaisesRegex(ValueError, "поле acceptance_test_cases"):
            self.parse()
        self.plan["acceptance_test_cases"] = [self.case(action="x" * 401)]
        with self.assertRaisesRegex(ValueError, "поле acceptance_test_cases"):
            self.parse()

    def test_more_than_ten_test_cases_are_rejected(self):
        self.plan["acceptance_test_cases"] = [
            self.case(criterion_id=f"AC-{index:02d}")
            for index in range(11)
        ]
        with self.assertRaisesRegex(ValueError, "acceptance_test_cases"):
            self.parse()


if __name__ == "__main__":
    unittest.main()
