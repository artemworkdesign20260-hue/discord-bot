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
        with self.assertRaisesRegex(ValueError, "не надав"):
            parse_review_response('{"approved": false, "issues": [" ", ""]}')


class DualBrainPlanReviewTests(unittest.IsolatedAsyncioTestCase):
    def test_text_chunks_cover_source_with_exact_overlap(self):
        from dual_brain import _text_chunks

        source = "".join(str(index % 10) for index in range(137))
        chunks = _text_chunks(source, chunk_size=40, overlap=7)

        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(0 < len(chunk) <= 40 for chunk in chunks))
        rebuilt = chunks[0]
        for previous, current in zip(chunks, chunks[1:]):
            self.assertEqual(previous[-7:], current[:7])
            rebuilt += current[7:]
        self.assertEqual(rebuilt, source)

    def test_text_chunks_reject_invalid_size_and_overlap(self):
        from dual_brain import _text_chunks

        for chunk_size, overlap in (
            (0, 0), (10, -1), (10, 10), (10, 11),
            (True, 0), (10, True), (10.5, 0), (10, 1.5),
        ):
            with self.subTest(chunk_size=chunk_size, overlap=overlap):
                with self.assertRaisesRegex(ValueError, "Некоректні параметри"):
                    _text_chunks("some source", chunk_size, overlap)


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
    def test_structure_map_includes_nested_imported_module_call_chain(self):
        from dual_brain import _python_structure_context

        source = (
            "import integrations.discord_api\n"
            "def publish():\n"
            "    return integrations.discord_api.send_message()\n"
        )
        context = _python_structure_context(source)
        self.assertIn(
            "publish -> integrations.discord_api.send_message",
            context,
        )

    def test_structure_map_includes_module_calls_from_import(self):
        from dual_brain import _python_structure_context

        source = (
            "from discord.ext import commands as discord_commands\n"
            "def create_client():\n"
            "    return discord_commands.Bot(command_prefix='!')\n"
        )
        context = _python_structure_context(source)
        self.assertIn(
            "create_client -> discord_commands.Bot",
            context,
        )

    async def test_structure_map_includes_calls_through_imported_module_alias(self):
        from dual_brain import _python_structure_context

        source = (
            "import helpers as helper_lib\n"
            "def build_bot():\n"
            "    return helper_lib.create_bot()\n"
        )
        context = _python_structure_context(source)
        self.assertIn("build_bot -> helper_lib.create_bot", context)

    def test_structure_map_does_not_assign_lambda_calls_to_parent(self):
        from dual_brain import _python_structure_context

        source = (
            "def outer():\n"
            "    callback = lambda: sensitive_helper()\n"
            "    return True\n"
            "def sensitive_helper():\n"
            "    return False\n"
        )
        context = _python_structure_context(source)
        self.assertNotIn("outer -> sensitive_helper", context)

    def test_structure_map_rejects_non_positive_limits(self):
        from dual_brain import _python_structure_context

        for limit in (0, -1, True, 1.5):
            with self.subTest(limit=limit):
                with self.assertRaisesRegex(ValueError, "Ліміт структурної карти"):
                    _python_structure_context("def helper(): pass", limit=limit)

    def test_structure_map_does_not_assign_nested_function_calls_to_parent(self):
        from dual_brain import _python_structure_context

        source = (
            "def outer():\n"
            "    def nested():\n"
            "        return sensitive_helper()\n"
            "    return True\n"
            "def sensitive_helper():\n"
            "    return False\n"
        )
        context = _python_structure_context(source)
        self.assertIn("outer", context)
        self.assertNotIn("outer -> sensitive_helper", context)


    def test_class_method_map_includes_imported_api_calls(self):
        from dual_brain import _python_structure_context

        source = (
            "from discord.ext import commands\n"
            "class BotFactory:\n"
            "    def create(self):\n"
            "        return commands.Bot(command_prefix='!')\n"
        )
        context = _python_structure_context(source)
        self.assertIn(
            "BotFactory.create -> commands.Bot",
            context,
        )

    def test_class_method_map_includes_instance_dependency_calls(self):
        from dual_brain import _python_structure_context

        source = (
            "class DiscordBot:\n"
            "    def sync(self):\n"
            "        return self.bot.tree.sync()\n"
        )
        context = _python_structure_context(source)
        self.assertIn(
            "DiscordBot.sync -> self.bot.tree.sync",
            context,
        )

    def test_class_method_map_includes_top_level_helper_calls(self):
        from dual_brain import _python_structure_context

        source = (
            "def configure():\n"
            "    return True\n"
            "class BotFactory:\n"
            "    def create(self):\n"
            "        configure()\n"
        )
        context = _python_structure_context(source)
        self.assertIn(
            "BotFactory.create -> configure",
            context,
        )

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


    def test_truncated_structure_map_preserves_early_and_late_symbols(self):
        from dual_brain import _python_structure_context

        source = "\n".join(
            [f"def generated_helper_{index:03d}(): return {index}" for index in range(220)]
        )
        context = _python_structure_context(source, limit=1200)

        self.assertLessEqual(len(context), 1200)
        self.assertIn("generated_helper_000", context)
        self.assertIn("generated_helper_219", context)
        self.assertIn("середину структурної карти скорочено", context)



if __name__ == "__main__":
    unittest.main()
