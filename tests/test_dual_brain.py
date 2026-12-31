import unittest

from dual_brain import parse_review_response, review_generated_project


class DualBrainReviewTests(unittest.TestCase):
    def test_parses_plain_json_approval(self):
        result = parse_review_response('{"approved": true, "issues": []}')
        self.assertEqual(result, {"approved": True, "issues": []})

    def test_parses_fenced_json_with_review_issues(self):
        result = parse_review_response(
            '```json\n{"approved": false, "issues": ["Missing token check"]}\n```'
        )
        self.assertFalse(result["approved"])
        self.assertEqual(result["issues"], ["Missing token check"])

    def test_rejects_non_json_review(self):
        with self.assertRaises(ValueError):
            parse_review_response("Looks good to me.")

    def test_rejects_missing_approval_flag(self):
        with self.assertRaises(ValueError):
            parse_review_response('{"issues": []}')

    def test_rejects_approved_review_with_unresolved_issues(self):
        with self.assertRaises(ValueError):
            parse_review_response(
                '{"approved": true, "issues": ["Still broken"]}'
            )

    def test_rejects_negative_review_without_explanation(self):
        with self.assertRaisesRegex(ValueError, "не надав"):
            parse_review_response('{"approved": false, "issues": []}')

    def test_rejects_negative_review_with_only_blank_issues(self):
        with self.assertRaisesRegex(ValueError, "некоректний список issues"):
            parse_review_response('{"approved": false, "issues": [" ", ""]}')

    def test_rejects_approval_when_issues_field_is_missing(self):
        with self.assertRaisesRegex(ValueError, "обов’язкове поле issues"):
            parse_review_response('{"approved": true}')

    def test_rejects_review_with_too_many_issues_instead_of_truncating(self):
        import json

        payload = {"approved": False, "issues": [f"issue {index}" for index in range(21)]}
        with self.assertRaisesRegex(ValueError, "некоректний список issues"):
            parse_review_response(json.dumps(payload))

    def test_rejects_review_with_blank_issue_mixed_with_valid_issue(self):
        with self.assertRaisesRegex(ValueError, "некоректний список issues"):
            parse_review_response(
                '{"approved": false, "issues": ["real issue", "  "]}'
            )


class DualBrainPlanReviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_groq_reviewer_receives_the_technical_plan(self):
        prompts = []

        async def fake_groq(prompt, max_output_tokens, return_metadata):
            prompts.append(prompt)
            return {"content": '{"approved": true, "issues": []}'}

        result = await review_generated_project(
            client_task="Create a Discord bot.",
            files={"main.py": "import discord\n", "requirements.txt": "discord.py==2.7.1\n"},
            bot2=False, special_requirements="",
            technical_plan='{"summary":"Planned","acceptance_criteria":["/ping works"]}',
            groq_request=fake_groq,
        )
        self.assertTrue(result["approved"])
        self.assertIn("/ping works", prompts[0])


    async def test_chunk_review_receives_whole_file_structure_map(self):
        prompts = []
        source = (
            "import os\n"
            "def early_entry():\n"
            "    return late_helper()\n"
            + "# filler\n" * 700
            + "def late_helper():\n"
              "    return os.getenv('SAFE_VALUE')\n"
        )

        async def fake_groq(prompt, max_output_tokens, return_metadata):
            prompts.append(prompt)
            return {"content": '{"approved": true, "issues": []}'}

        result = await review_generated_project(
            client_task="Create a Discord bot.",
            files={"main.py": source},
            bot2=False,
            special_requirements="",
            technical_plan="Keep helper functions connected.",
            groq_request=fake_groq,
        )
        self.assertTrue(result["approved"])
        self.assertGreaterEqual(len(prompts), 2)
        self.assertIn("late_helper", prompts[0])
        self.assertIn("early_entry -> late_helper", prompts[0])
        self.assertIn("СТРУКТУРНА КАРТА ВСЬОГО ФАЙЛУ", prompts[0])

    async def test_reviews_every_generated_python_file_not_only_main(self):
        prompts = []

        async def fake_groq(prompt, max_output_tokens, return_metadata):
            prompts.append(prompt)
            return {"content": '{"approved": true, "issues": []}'}

        result = await review_generated_project(
            client_task="Create a Discord bot.",
            files={
                "main.py": "from helper import run\n",
                "helper.py": "def run():\n    return True\n",
                "nested/worker.py": "def work():\\n    return False\\n",
                "requirements.txt": "discord.py==2.7.1\\n",
                "README.md": "Documentation only.",
            },
            bot2=False,
            special_requirements="",
            groq_request=fake_groq,
        )

        self.assertTrue(result["approved"])
        self.assertEqual(len(prompts), 5)
        self.assertIn("ВМІСТ ФАЙЛУ main.py", prompts[0])
        self.assertIn("ВМІСТ ФАЙЛУ helper.py", prompts[1])
        self.assertIn("ВМІСТ ФАЙЛУ nested/worker.py", prompts[2])
        self.assertIn("ВМІСТ ФАЙЛУ requirements.txt", prompts[3])
        self.assertFalse(any("README.md" in prompt for prompt in prompts))

    async def test_project_structure_map_connects_imports_and_symbols_across_files(self):
        from dual_brain import _project_structure_context

        context = _project_structure_context({
            "main.py": "from helper import run\n\ndef start():\n    return run()\n",
            "helper.py": "def run():\n    return True\n",
        })
        self.assertIn("main.py", context)
        self.assertIn("from helper import run", context)
        self.assertIn("helper.py", context)
        self.assertIn("definitions=[run]", context)

    async def test_each_review_chunk_receives_cross_file_project_map(self):
        prompts = []

        async def fake_groq(prompt, max_output_tokens, return_metadata):
            prompts.append(prompt)
            return {"content": '{"approved": true, "issues": []}'}

        await review_generated_project(
            client_task="Create a Discord bot.",
            files={
                "main.py": "from helper import run\n",
                "helper.py": "def run():\n    return True\n",
            },
            bot2=False,
            special_requirements="",
            groq_request=fake_groq,
        )
        self.assertEqual(len(prompts), 3)
        for prompt in prompts:
            self.assertIn("КАРТА ВСЬОГО ПРОЄКТУ", prompt)
            self.assertIn("from helper import run", prompt)
            self.assertIn("definitions=[run]", prompt)

    async def test_aggregate_review_rejects_more_than_twenty_issues_without_truncating(self):
        calls = 0

        async def fake_groq(prompt, max_output_tokens, return_metadata):
            nonlocal calls
            calls += 1
            return {
                "content": (
                    '{"approved": false, "issues": '
                    '["issue_' + str(calls * 2 - 1) + '", '
                    '"issue_' + str(calls * 2) + '"]}'
                )
            }

        with self.assertRaisesRegex(ValueError, "понад 20 унікальних проблем"):
            await review_generated_project(
                client_task="Review this generated project.",
                files={"main.py": "x" * 50000},
                bot2=False,
                special_requirements="",
                groq_request=fake_groq,
            )
        self.assertGreater(calls, 1)
        self.assertLessEqual(calls, 15)

    async def test_project_wide_integration_review_can_reject_cross_file_issue(self):
        prompts = []

        async def fake_groq(prompt, max_output_tokens, return_metadata):
            prompts.append(prompt)
            if "Підсумкова перевірка" in prompt or "reviewer інтеграції" in prompt:
                return {
                    "content": (
                        '{"approved": false, '
                        '"issues": ["main.py imports missing helper.run"]}'
                    )
                }
            return {"content": '{"approved": true, "issues": []}'}

        result = await review_generated_project(
            client_task="Create a Discord bot.",
            files={
                "main.py": "from helper import run\n",
                "worker.py": "def start():\n    return True\n",
            },
            bot2=False,
            special_requirements="",
            groq_request=fake_groq,
        )

        self.assertFalse(result["approved"])
        self.assertIn("missing helper.run", result["issues"][0])
        self.assertEqual(len(prompts), 3)
        self.assertIn("КАРТА ВСЬОГО ПРОЄКТУ", prompts[-1])
        self.assertIn("усі схвалені", prompts[-1])

    async def test_integration_review_budget_is_reserved_before_any_groq_call(self):
        from unittest.mock import patch

        calls = 0

        async def fake_groq(prompt, max_output_tokens, return_metadata):
            nonlocal calls
            calls += 1
            return {"content": '{"approved": true, "issues": []}'}

        with patch("dual_brain.MAX_REVIEW_REQUESTS_PER_PROJECT", 2):
            with self.assertRaisesRegex(ValueError, "ліміт запитів"):
                await review_generated_project(
                    client_task="Create a Discord bot.",
                    files={"main.py": "import discord\n", "helper.py": "def run():\n    pass\n"},
                    bot2=False,
                    special_requirements="",
                    groq_request=fake_groq,
                )
        self.assertEqual(calls, 0)

    async def test_structure_map_includes_calls_between_class_methods(self):
        from dual_brain import _python_structure_context

        source = (
            "class Worker:\n"
            "    def start(self):\n"
            "        return self.prepare()\n"
            "    def prepare(self):\n"
            "        return self.finish()\n"
            "    def finish(self):\n"
            "        return True\n"
        )
        context = _python_structure_context(source)
        self.assertIn("Worker.start -> Worker.prepare", context)
        self.assertIn("Worker.prepare -> Worker.finish", context)

    async def test_review_chunk_budget_rejects_oversized_project_before_calling_groq(self):
        from unittest.mock import patch

        calls = 0

        async def fake_groq(prompt, max_output_tokens, return_metadata):
            nonlocal calls
            calls += 1
            return {"content": '{"approved": true, "issues": []}'}

        with patch("dual_brain.MAX_REVIEW_REQUESTS_PER_PROJECT", 1):
            with self.assertRaisesRegex(ValueError, "ліміт запитів"):
                await review_generated_project(
                    client_task="Create a Discord bot.",
                    files={"main.py": "x" * 6000},
                    bot2=False,
                    special_requirements="",
                    groq_request=fake_groq,
                )
        self.assertEqual(calls, 0)

    async def test_review_total_deadline_cancels_stalled_groq_request(self):
        import asyncio
        from unittest.mock import patch

        async def stalled_groq(prompt, max_output_tokens, return_metadata):
            await asyncio.sleep(0.1)
            return {"content": '{"approved": true, "issues": []}'}

        with patch("dual_brain.REVIEW_PROJECT_DEADLINE_SECONDS", 0.01):
            with self.assertRaises(TimeoutError):
                await review_generated_project(
                    client_task="Create a Discord bot.",
                    files={"main.py": "import discord\\n"},
                    bot2=False,
                    special_requirements="",
                    groq_request=stalled_groq,
                )


    async def test_truncated_but_valid_json_review_is_rejected(self):
        async def fake_groq(prompt, max_output_tokens, return_metadata):
            return {
                "content": '{"approved": true, "issues": []}',
                "finish_reason": "length",
            }

        with self.assertRaisesRegex(ValueError, "обрізав відповідь"):
            await review_generated_project(
                client_task="Create a Discord bot.",
                files={"main.py": "import discord\\n"},
                bot2=False,
                special_requirements="",
                groq_request=fake_groq,
            )

    async def test_empty_negative_review_fails_closed_in_project_review(self):
        async def fake_groq(prompt, max_output_tokens, return_metadata):
            return {"content": '{"approved": false, "issues": []}'}

        with self.assertRaisesRegex(ValueError, "не надав"):
            await review_generated_project(
                client_task="Create a Discord bot.",
                files={"main.py": "import discord\n"},
                bot2=False,
                special_requirements="",
                groq_request=fake_groq,
            )


if __name__ == "__main__":
    unittest.main()
