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

    def test_rejects_missing_issues_field(self):
        with self.assertRaisesRegex(ValueError, "рівно поля"):
            parse_review_response('{"approved": true}')

    def test_rejects_unexpected_review_fields(self):
        with self.assertRaisesRegex(ValueError, "рівно поля"):
            parse_review_response(
                '{"approved": true, "issues": [], "confidence": 1.0}'
            )

    def test_rejects_duplicate_approval_field(self):
        with self.assertRaisesRegex(ValueError, "повторив JSON-поле"):
            parse_review_response(
                '{"approved": false, "approved": true, "issues": []}'
            )

    def test_rejects_json_embedded_in_unrequested_prose(self):
        with self.assertRaisesRegex(ValueError, "текст поза"):
            parse_review_response(
                'Review result: {"approved": true, "issues": []}'
            )

    def test_rejects_malformed_fenced_json_block(self):
        with self.assertRaisesRegex(ValueError, "некоректний JSON-блок"):
            parse_review_response(
                '```json\n{"approved": true, "issues": []}\nextra\n```'
            )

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
        with self.assertRaisesRegex(ValueError, "не надав"):
            parse_review_response('{"approved": false, "issues": [" ", ""]}')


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

    async def test_reviewer_must_trace_behavior_not_command_names(self):
        prompts = []

        async def fake_groq(prompt, max_output_tokens, return_metadata):
            prompts.append(prompt)
            return {"content": '{"approved": true, "issues": []}'}

        await review_generated_project(
            client_task="Create a moderation bot with /ban.",
            files={"main.py": "import discord\\n"},
            bot2=False,
            special_requirements="",
            technical_plan=(
                '{"summary":"Moderation bot",'
                '"commands":["/ban"],'
                '"acceptance_criteria":["/ban checks permissions and bans the target"]}'
            ),
            groq_request=fake_groq,
        )

        self.assertIn("кожним критерієм приймання", prompts[0])
        self.assertIn("перевірки дозволів", prompts[0])
        self.assertIn("фактичну дію", prompts[0])
        self.assertIn("Не вважай саму назву slash-команди", prompts[0])
        self.assertIn("критерій, символ/команду й причину", prompts[0])
        self.assertIn("/ban checks permissions and bans the target", prompts[0])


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
                "main.py": "from helper import run\\n",
                "helper.py": "def run():\\n    return True\\n",
                "nested/worker.py": "def work():\\n    return False\\n",
                "requirements.txt": "discord.py==2.7.1\\n",
                "README.md": "Documentation only.",
            },
            bot2=False,
            special_requirements="",
            groq_request=fake_groq,
        )

        self.assertTrue(result["approved"])
        self.assertEqual(len(prompts), 4)
        self.assertIn("ВМІСТ ФАЙЛУ main.py", prompts[0])
        self.assertIn("ВМІСТ ФАЙЛУ helper.py", prompts[1])
        self.assertIn("ВМІСТ ФАЙЛУ nested/worker.py", prompts[2])
        self.assertIn("ВМІСТ ФАЙЛУ requirements.txt", prompts[3])
        self.assertFalse(any("README.md" in prompt for prompt in prompts))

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


    async def test_malformed_later_chunk_cannot_follow_earlier_approval(self):
        calls = 0

        async def fake_groq(prompt, max_output_tokens, return_metadata):
            nonlocal calls
            calls += 1
            if calls == 1:
                return {"content": '{"approved": true, "issues": []}'}
            return {"content": "Approved, no issues found."}

        source = "value = 1\\n" * 900
        with self.assertRaisesRegex(ValueError, "текст поза"):
            await review_generated_project(
                client_task="Create a Discord bot.",
                files={"main.py": source},
                bot2=False,
                special_requirements="",
                groq_request=fake_groq,
            )
        self.assertGreaterEqual(calls, 2)


if __name__ == "__main__":
    unittest.main()
