import unittest

from project_generation import generate_discord_project, _build_technical_plan, _extract_python, _readme, _requirements


async def _fake_plan(*args, **kwargs):
    return (
        '{"summary":"Discord bot","features":["basic bot"],"commands":["/ping"],'
        '"data_and_state":[],"integrations":[],"constraints":["Use DISCORD_TOKEN"],'
        '"implementation_steps":["Build command handler"],'
        '"acceptance_criteria":["/ping responds"]}'
    )

class ProjectGenerationTests(unittest.IsolatedAsyncioTestCase):
    async def test_groq_plan_continuation_preserves_spaces_inside_json_strings(self):
        responses = [
            {"content": '{"summary":"Plan with ', "finish_reason": "length"},
            {
                "content": (
                    'spaces","features":[],"commands":[],"data_and_state":[],'
                    '"integrations":[],"constraints":[],"implementation_steps":[],'
                    '"acceptance_criteria":[]}'
                ),
                "finish_reason": "stop",
            },
        ]

        async def fake_groq(prompt, max_output_tokens, return_metadata):
            return responses.pop(0)

        plan = await _build_technical_plan("task", "", False, fake_groq)
        self.assertIn('"summary": "Plan with spaces"', plan)

    def test_extract_python_preserves_trailing_whitespace_for_truncated_chunks(self):
        truncated = "import discord\nasync def helper():\n    "
        extracted = _extract_python(truncated, preserve_trailing=True)
        self.assertEqual(extracted, truncated)
        self.assertTrue(extracted.endswith("\n    "))

    async def test_gemini_continuation_preserves_trailing_indentation(self):
        responses = [
            {
                "content": "import discord\nasync def helper():\n    ",
                "finish_reason": "length",
            },
            {"content": "return True\n", "finish_reason": "stop"},
        ]

        async def fake_gemini(prompt, max_output_tokens, return_metadata):
            return responses.pop(0)

        async def fake_review(**kwargs):
            return {"approved": True, "issues": []}

        files = await generate_discord_project(
            client_task="Створи Discord-бота.",
            groq_request=lambda *args, **kwargs: None,
            planning_request=_fake_plan,
            code_request=fake_gemini,
            review_request=fake_review,
            validate_project=lambda files, bot2, require_discord: [],
            bot2=False,
            special_requirements="",
            max_task_length=12000,
        )

        self.assertIn("async def helper():\n    return True\n", files["main.py"])

    def test_readme_does_not_disclose_the_client_task(self):
        task = "ПРИВАТНЕ_ТЕХНІЧНЕ_ЗАВДАННЯ_" * 100
        readme = _readme("discord.py==2.7.1\\n")
        self.assertNotIn(task, readme)
        self.assertNotIn("Технічне завдання", readme)
        self.assertIn("discord.py==2.7.1", readme)

    def test_bot2_readme_documents_database_moderators_and_render(self):
        readme = _readme(
            "discord.py==2.7.1\\nasyncpg==0.31.0\\n",
            bot2=True,
            source='DATABASE_URL = os.getenv("DATABASE_URL")',
        )
        for required in (
            "DISCORD_TOKEN",
            "DATABASE_URL",
            "BOT2_MIN_GUILD_MEMBERS",
            "PostgreSQL",
            "moderator",
            "ручне підтвердження",
            "Render deployment",
            "python main.py",
            "python main.py --self-test",
        ):
            with self.subTest(required=required):
                self.assertIn(required.casefold(), readme.casefold())

    def test_bot2_readme_uses_health_endpoint_instead_of_root(self):
        readme = _readme("discord.py==2.7.1\\n", bot2=True)
        self.assertIn("GET /health повертає", readme)
        self.assertNotIn("GET / повертає", readme)

    def test_regular_bot_readme_keeps_root_health_endpoint(self):
        readme = _readme("discord.py==2.7.1\\n", bot2=False)
        self.assertIn("GET / повертає", readme)


    async def test_long_task_is_rejected_without_silent_truncation(self):
        calls = []

        async def fake_groq_request(prompt, max_output_tokens, return_metadata):
            calls.append(prompt)
            return {"content": "unused", "finish_reason": "stop"}

        with self.assertRaisesRegex(ValueError, "не обрізатиме вимоги мовчки"):
            await generate_discord_project(
                client_task="x" * 5001,
                groq_request=fake_groq_request,
                planning_request=_fake_plan,
                code_request=fake_groq_request,
                review_request=lambda **kwargs: {"approved": True, "issues": []},
                validate_project=lambda files, bot2, require_discord: [],
                bot2=False,
                special_requirements="",
                max_task_length=12000,
            )
        self.assertEqual(calls, [])

    async def test_bot2_long_task_is_rejected_at_its_lower_context_limit(self):
        calls = []

        async def fake_groq_request(prompt, max_output_tokens, return_metadata):
            calls.append(prompt)
            return {"content": "unused", "finish_reason": "stop"}

        with self.assertRaisesRegex(ValueError, r"3501 > 3500"):
            await generate_discord_project(
                client_task="x" * 3501,
                groq_request=fake_groq_request,
                planning_request=_fake_plan,
                code_request=fake_groq_request,
                review_request=lambda **kwargs: {"approved": True, "issues": []},
                validate_project=lambda files, bot2, require_discord: [],
                bot2=True,
                special_requirements="",
                max_task_length=12000,
            )
        self.assertEqual(calls, [])

    async def test_failed_groq_request_is_not_repeated_by_generation_loop(self):
        calls = []

        async def failing_groq_request(prompt, max_output_tokens, return_metadata):
            calls.append(prompt)
            raise RuntimeError("temporary Groq failure after internal retries")

        with self.assertRaisesRegex(RuntimeError, "вбудованих повторних спроб"):
            await generate_discord_project(
                client_task="Створи Discord-бота.",
                groq_request=failing_groq_request,
                planning_request=_fake_plan,
                code_request=failing_groq_request,
                review_request=lambda **kwargs: {"approved": True, "issues": []},
                validate_project=lambda files, bot2, require_discord: [],
                bot2=False,
                special_requirements="",
                max_task_length=12000,
            )

        self.assertEqual(len(calls), 1)

    async def test_failed_continuation_is_not_retried_as_new_full_generation(self):
        calls = []

        async def failing_continuation(prompt, max_output_tokens, return_metadata):
            calls.append(prompt)
            if len(calls) == 1:
                return {
                    "content": (
                        "import discord\n"
                        "from discord.ext import commands\n"
                        "bot = commands.Bot(command_prefix='!', intents=discord.Intents.default())"
                    ),
                    "finish_reason": "length",
                }
            raise RuntimeError("temporary Groq continuation failure")

        with self.assertRaisesRegex(RuntimeError, "не зміг продовжити"):
            await generate_discord_project(
                client_task="Створи Discord-бота.",
                groq_request=failing_continuation,
                planning_request=_fake_plan,
                code_request=failing_continuation,
                review_request=lambda **kwargs: {"approved": True, "issues": []},
                validate_project=lambda files, bot2, require_discord: [],
                bot2=False,
                special_requirements="",
                max_task_length=12000,
            )

        self.assertEqual(len(calls), 2)

    async def test_groq_continuation_is_joined_with_real_newlines(self):
        responses = [
            {
                "content": (
                    "import os\n"
                    "import asyncio\n"
                    "import discord\n"
                    "from discord.ext import commands\n"
                    "from aiohttp import web\n"
                    "bot = commands.Bot(command_prefix='!', intents=discord.Intents.default())"
                ),
                "finish_reason": "length",
            },
            {
                "content": (
                    "\n@bot.event\n"
                    "async def on_ready():\n"
                    "    print('ready')"
                ),
                "finish_reason": "stop",
            },
        ]
        calls = []

        async def fake_groq_request(prompt, max_output_tokens, return_metadata):
            calls.append(prompt)
            return responses.pop(0)

        async def fake_groq_review(**kwargs):
            return {"approved": True, "issues": []}

        files = await generate_discord_project(
            client_task="Створи простого Discord-бота.",
            groq_request=fake_groq_request,
            planning_request=_fake_plan,
            code_request=fake_groq_request,
            review_request=fake_groq_review,
            validate_project=lambda files, bot2, require_discord: [],
            bot2=False,
            special_requirements="",
            max_task_length=12000,
        )

        self.assertEqual(len(calls), 2)
        self.assertIn("Створи простого Discord-бота.", calls[1])
        self.assertIn("Build command handler", calls[1])
        self.assertIn("ПОВНИЙ КОД main.py", calls[1])
        self.assertEqual(calls[1].count("import os"), 1)
        self.assertIn("ПОВНИЙ КОД main.py", calls[1])
        self.assertIn("\n@bot.event", files["main.py"])
        self.assertNotIn("\\n@bot.event", files["main.py"])
        self.assertIn(".env\n", files[".gitignore"])
        self.assertIn("__pycache__/\n", files[".gitignore"])
        self.assertNotIn("\\n", files[".gitignore"])



    async def test_missing_gemini_provider_fails_closed_without_using_groq(self):
        groq_calls = []

        async def fake_groq_request(*args, **kwargs):
            groq_calls.append(args)
            return {"content": "print('Groq must not write this')", "finish_reason": "stop"}

        with self.assertRaisesRegex(RuntimeError, "Gemini code provider is required"):
            await generate_discord_project(
                client_task="Створи Discord-бота.",
                groq_request=fake_groq_request,
                planning_request=_fake_plan,
                code_request=None,
                review_request=lambda **kwargs: {"approved": True, "issues": []},
                validate_project=lambda files, bot2, require_discord: [],
                bot2=False,
                special_requirements="",
                max_task_length=12000,
            )

        self.assertEqual(groq_calls, [])

    async def test_missing_groq_reviewer_fails_closed(self):
        async def fake_gemini(*args, **kwargs):
            return {"content": "print('code')", "finish_reason": "stop"}

        with self.assertRaisesRegex(RuntimeError, "Groq code reviewer is required"):
            await generate_discord_project(
                client_task="Створи Discord-бота.",
                groq_request=lambda *args, **kwargs: None,
                planning_request=_fake_plan,
                code_request=fake_gemini,
                review_request=None,
                validate_project=lambda files, bot2, require_discord: [],
                bot2=False,
                special_requirements="",
                max_task_length=12000,
            )

    async def test_gemini_generates_and_groq_review_requests_targeted_fix(self):
        generation_prompts = []
        reviewed_sources = []
        review_count = 0

        async def fake_gemini(prompt, max_output_tokens, return_metadata):
            generation_prompts.append(prompt)
            if len(generation_prompts) == 1:
                return {
                    "content": "import discord\nDISCORD_TOKEN = None",
                    "finish_reason": "stop",
                }
            return {
                "content": "import discord\nDISCORD_TOKEN = os.getenv('DISCORD_TOKEN')",
                "finish_reason": "stop",
            }

        async def fake_groq_review(**kwargs):
            nonlocal review_count
            review_count += 1
            reviewed_sources.append(kwargs["files"]["main.py"])
            if review_count == 1:
                return {"approved": False, "issues": ["Додай перевірку наявності DISCORD_TOKEN."]}
            return {"approved": True, "issues": []}

        async def forbidden_groq_writer(*args, **kwargs):
            raise AssertionError("Groq must not be used to write code")

        files = await generate_discord_project(
            client_task="Створи Discord-бота.",
            groq_request=forbidden_groq_writer,
            planning_request=_fake_plan,
            code_request=fake_gemini,
            review_request=fake_groq_review,
            validate_project=lambda files, bot2, require_discord: [],
            bot2=False,
            special_requirements="",
            max_task_length=12000,
        )

        self.assertEqual(len(generation_prompts), 2)
        self.assertEqual(review_count, 2)
        self.assertIn("Додай перевірку наявності DISCORD_TOKEN.", generation_prompts[1])
        self.assertIn(
            "ПОПЕРЕДНЯ ВЕРСІЯ main.py — ЗБЕРЕЖИ ВСЮ НЕЗАТРОНУТУ ФУНКЦІОНАЛЬНІСТЬ:",
            generation_prompts[1],
        )
        self.assertIn(
            "import discord\nDISCORD_TOKEN = None",
            generation_prompts[1],
        )
        self.assertIn(
            "Не видаляй і не спрощуй функціональність",
            generation_prompts[1],
        )
        self.assertIn("\nЦЕ СПРОБА ВИПРАВЛЕННЯ", generation_prompts[1])
        self.assertIn("\nКОНКРЕТНІ ПОМИЛКИ, ЯКІ ПОТРІБНО ВИПРАВИТИ:", generation_prompts[1])
        self.assertIn("DISCORD_TOKEN = None", reviewed_sources[0])
        self.assertIn("os.getenv('DISCORD_TOKEN')", reviewed_sources[1])
        self.assertIn("os.getenv('DISCORD_TOKEN')", files["main.py"])
        self.assertNotIn("DISCORD_TOKEN = None", files["main.py"])


    async def test_inconsistent_groq_review_metadata_fails_closed(self):
        invalid_reviews = [
            {"approved": True, "issues": ["unfixed issue"]},
            {"approved": True, "issues": "not a list"},
            {"approved": False, "issues": []},
            {"approved": False, "issues": [None]},
        ]

        async def code_request(prompt, max_output_tokens, return_metadata):
            return {"content": "import discord\n", "finish_reason": "stop"}

        for review_result in invalid_reviews:
            async def reviewer(**kwargs):
                return review_result

            with self.subTest(review=review_result):
                with self.assertRaisesRegex(RuntimeError, "Groq reviewer"):
                    await generate_discord_project(
                        client_task="Створи Discord-бота.",
                        groq_request=lambda *args, **kwargs: None,
                        planning_request=_fake_plan,
                        code_request=code_request,
                        review_request=reviewer,
                        validate_project=lambda files, **kwargs: [],
                        bot2=False,
                        special_requirements="",
                        max_task_length=5000,
                    )


    async def test_full_special_requirements_are_passed_to_gemini(self):
        captured = {}

        async def fake_code(prompt, max_output_tokens, return_metadata):
            captured["prompt"] = prompt
            return {"content": "import discord\n"}

        async def fake_review(**kwargs):
            return {"approved": True, "issues": []}

        special = "CUSTOM_REQUIREMENT_" * 40
        await generate_discord_project(
            client_task="Створи Discord-бота.",
            groq_request=fake_code,
            planning_request=_fake_plan,
            code_request=fake_code,
            review_request=fake_review,
            validate_project=lambda files, **kwargs: [],
            bot2=False,
            special_requirements=special,
            max_task_length=5000,
        )
        self.assertIn(special, captured["prompt"])

    async def test_oversized_special_requirements_fail_instead_of_truncating(self):
        async def unused_code(*args, **kwargs):
            raise AssertionError("Gemini must not be called for oversized requirements")

        async def unused_review(**kwargs):
            raise AssertionError("Groq reviewer must not be called")

        with self.assertRaisesRegex(ValueError, r"5001 > 5000"):
            await generate_discord_project(
                client_task="Створи Discord-бота.",
                groq_request=unused_code,
                planning_request=_fake_plan,
                code_request=unused_code,
                review_request=unused_review,
                validate_project=lambda files, **kwargs: [],
                bot2=False,
                special_requirements="x" * 5001,
                max_task_length=5000,
            )



    async def test_groq_plans_before_gemini_and_plan_is_reviewed(self):
        events = []
        plan = await _fake_plan()
        async def planner(prompt, max_output_tokens, return_metadata):
            events.append("plan")
            return plan
        async def gemini(prompt, max_output_tokens, return_metadata):
            events.append("gemini")
            self.assertIn("ПЛАН РЕАЛІЗАЦІЇ, СКЛАДЕНИЙ GROQ", prompt)
            self.assertIn("Build command handler", prompt)
            return {"content": "import discord", "finish_reason": "stop"}
        async def reviewer(**kwargs):
            events.append("review")
            self.assertIn("Build command handler", kwargs["technical_plan"])
            return {"approved": True, "issues": []}
        await generate_discord_project(
            client_task="Створи Discord-бота.",
            groq_request=planner, planning_request=planner,
            code_request=gemini, review_request=reviewer,
            validate_project=lambda files, **kwargs: [], bot2=False,
            special_requirements="", max_task_length=5000,
        )
        self.assertEqual(events, ["plan", "gemini", "review"])

    async def test_gemini_generation_deadline_cancels_stalled_request(self):
        import asyncio
        import project_generation
        original_deadline = project_generation.GEMINI_PROJECT_DEADLINE_SECONDS
        project_generation.GEMINI_PROJECT_DEADLINE_SECONDS = 0.02
        cancelled = []

        async def stalled_gemini(prompt, max_output_tokens, return_metadata):
            try:
                await asyncio.sleep(1)
            except asyncio.CancelledError:
                cancelled.append(True)
                raise

        try:
            with self.assertRaisesRegex(RuntimeError, "часовий ліміт генерації коду Gemini"):
                await generate_discord_project(
                    client_task="Створи Discord-бота.",
                    groq_request=lambda *args, **kwargs: None,
                    planning_request=_fake_plan,
                    code_request=stalled_gemini,
                    review_request=lambda **kwargs: {"approved": True, "issues": []},
                    validate_project=lambda files, **kwargs: [],
                    bot2=False,
                    special_requirements="",
                    max_task_length=5000,
                )
        finally:
            project_generation.GEMINI_PROJECT_DEADLINE_SECONDS = original_deadline

        self.assertEqual(cancelled, [True])

    async def test_gemini_request_budget_caps_generation_and_continuations(self):
        import project_generation
        original_budget = project_generation.MAX_GEMINI_REQUESTS_PER_PROJECT
        project_generation.MAX_GEMINI_REQUESTS_PER_PROJECT = 2
        calls = []

        async def truncated_gemini(prompt, max_output_tokens, return_metadata):
            calls.append(prompt)
            return {
                "content": (
                    "import discord\\n"
                    "from discord.ext import commands\\n"
                    "bot = commands.Bot(command_prefix='!', intents=discord.Intents.default())"
                ),
                "finish_reason": "length",
            }

        try:
            with self.assertRaisesRegex(RuntimeError, "загальний ліміт Gemini-запитів"):
                await generate_discord_project(
                    client_task="Створи Discord-бота.",
                    groq_request=lambda *args, **kwargs: None,
                    planning_request=_fake_plan,
                    code_request=truncated_gemini,
                    review_request=lambda **kwargs: {"approved": True, "issues": []},
                    validate_project=lambda files, **kwargs: [],
                    bot2=False,
                    special_requirements="",
                    max_task_length=5000,
                )
        finally:
            project_generation.MAX_GEMINI_REQUESTS_PER_PROJECT = original_budget

        self.assertEqual(len(calls), 2)




    async def test_gemini_multiple_continuations_preserve_leading_indentation(self):
        responses = [
            {"content": "import asyncio\nasync def main():", "finish_reason": "length"},
            {"content": "\n    print('middle')", "finish_reason": "length"},
            {"content": "\nif __name__ == '__main__':\n    asyncio.run(main())", "finish_reason": "stop"},
        ]
        prompts = []
        reviewed = []

        async def fake_gemini(prompt, max_output_tokens, return_metadata):
            prompts.append(prompt)
            return responses.pop(0)

        async def reviewer(**kwargs):
            reviewed.append(kwargs["files"]["main.py"])
            return {"approved": True, "issues": []}

        files = await generate_discord_project(
            client_task="Створи Discord-бота з багаточастинною генерацією.",
            groq_request=lambda *args, **kwargs: None,
            planning_request=_fake_plan,
            code_request=fake_gemini,
            review_request=reviewer,
            validate_project=lambda files, **kwargs: [],
            bot2=False,
            special_requirements="",
            max_task_length=5000,
        )

        self.assertEqual(len(prompts), 3)
        self.assertIn("print('middle')", prompts[2])
        self.assertIn("\n    print('middle')", files["main.py"])
        self.assertIn("asyncio.run(main())", files["main.py"])
        self.assertEqual(len(reviewed), 1)


    async def test_gemini_continuation_can_resume_mid_python_expression(self):
        responses = [
            {
                "content": (
                    "import discord\n"
                    "from discord.ext import commands\n"
                    "bot = commands.Bot(command_prefix="
                ),
                "finish_reason": "length",
            },
            {
                "content": "'!', intents=discord.Intents.default())",
                "finish_reason": "stop",
            },
        ]

        async def fake_gemini(prompt, max_output_tokens, return_metadata):
            return responses.pop(0)

        async def reviewer(**kwargs):
            return {"approved": True, "issues": []}

        files = await generate_discord_project(
            client_task="Створи Discord-бота з продовженням посеред рядка.",
            groq_request=lambda *args, **kwargs: None,
            planning_request=_fake_plan,
            code_request=fake_gemini,
            review_request=reviewer,
            validate_project=lambda files, **kwargs: [],
            bot2=False,
            special_requirements="",
            max_task_length=5000,
        )

        self.assertIn(
            "bot = commands.Bot(command_prefix='!', intents=discord.Intents.default())",
            files["main.py"],
        )


    async def test_repeated_gemini_truncation_never_reaches_validation_or_review(self):
        import project_generation

        original_budget = project_generation.MAX_GEMINI_REQUESTS_PER_PROJECT
        project_generation.MAX_GEMINI_REQUESTS_PER_PROJECT = 5
        calls = []
        validation_calls = []
        review_calls = []

        async def always_truncated(prompt, max_output_tokens, return_metadata):
            calls.append(prompt)
            return {
                "content": (
                    "import asyncio\n"
                    "import discord\n"
                    "from discord.ext import commands\n"
                    "bot = commands.Bot(command_prefix='!', intents=discord.Intents.default())"
                ),
                "finish_reason": "length",
            }

        async def validator(files, **kwargs):
            validation_calls.append(files)
            return []

        async def reviewer(**kwargs):
            review_calls.append(kwargs)
            return {"approved": True, "issues": []}

        try:
            with self.assertRaisesRegex(RuntimeError, "загальний ліміт Gemini-запитів"):
                await generate_discord_project(
                    client_task="Створи Discord-бота.",
                    groq_request=lambda *args, **kwargs: None,
                    planning_request=_fake_plan,
                    code_request=always_truncated,
                    review_request=reviewer,
                    validate_project=validator,
                    bot2=False,
                    special_requirements="",
                    max_task_length=5000,
                )
        finally:
            project_generation.MAX_GEMINI_REQUESTS_PER_PROJECT = original_budget

        self.assertEqual(len(calls), 5)
        self.assertEqual(validation_calls, [])
        self.assertEqual(review_calls, [])




class RequirementsDetectionTests(unittest.TestCase):
    def test_standard_library_imports_do_not_require_pip_packages(self):
        requirements = _requirements(
            "import asyncio\nimport json\nfrom pathlib import Path\n"
        )
        self.assertIn("discord.py==2.7.1", requirements)
        self.assertIn("aiohttp==3.14.5", requirements)
        self.assertNotIn("asyncio==", requirements)
        self.assertNotIn("json==", requirements)
        self.assertNotIn("pathlib==", requirements)

    def test_known_external_imports_are_mapped_to_pinned_packages(self):
        requirements = _requirements(
            "import discord\nimport asyncpg\nfrom PIL import Image\n"
        )
        self.assertIn("discord.py==2.7.1", requirements)
        self.assertIn("asyncpg==0.32.0", requirements)
        self.assertIn("Pillow==12.0.0", requirements)
        playwright_requirements = _requirements("import playwright\n")
        self.assertIn("playwright==1.65.3", playwright_requirements)

    def test_unknown_external_import_fails_closed_instead_of_being_omitted(self):
        with self.assertRaisesRegex(ValueError, "unknown_sdk"):
            _requirements("import unknown_sdk\n")

    def test_relative_import_fails_closed_for_single_file_project(self):
        with self.assertRaisesRegex(ValueError, "Відносні імпорти"):
            _requirements("from .helpers import build_bot\n")


    def test_literal_importlib_import_is_included_in_dependency_detection(self):
        requirements = _requirements(
            "import importlib\n"
            "module = importlib.import_module('requests.sessions')\n"
        )
        self.assertIn("requests==2.32.5", requirements)

    def test_aliased_import_module_is_included_in_dependency_detection(self):
        requirements = _requirements(
            "from importlib import import_module as load\n"
            "module = load('httpx')\n"
        )
        self.assertIn("httpx==0.28.1", requirements)

    def test_builtin_dynamic_import_unknown_package_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "unknown_sdk"):
            _requirements("__import__('unknown_sdk')\n")


    def test_assigned_importlib_callable_alias_is_detected(self):
        requirements = _requirements(
            "import importlib\n"
            "loader = importlib.import_module\n"
            "loader('requests')\n"
        )
        self.assertIn("requests==2.32.5", requirements)

    def test_assigned_builtin_import_callable_alias_is_detected(self):
        with self.assertRaisesRegex(ValueError, "unknown_sdk"):
            _requirements("loader = __import__\nloader('unknown_sdk')\n")

    def test_nonliteral_dynamic_import_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "буквальну назву модуля"):
            _requirements("import importlib\nimportlib.import_module(module_name)\n")

    def test_relative_dynamic_import_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "Відносні або порожні"):
            _requirements("import importlib\nimportlib.import_module('.helpers', package='bot')\n")

    def test_empty_builtin_dynamic_import_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "Відносні або порожні"):
            _requirements("__import__('')\n")


class TruncatedGroqPlanMetadataTests(unittest.IsolatedAsyncioTestCase):
    async def test_truncated_groq_plan_is_continued_and_validated_before_gemini(self):
        partial = (
            '{"summary":"Discord bot","features":["basic bot"],'
            '"commands":["/ping"],"data_and_state":[],"integrations":[],'
            '"constraints":["Use DISCORD_TOKEN"],'
            '"implementation_steps":["Build command handler"],'
        )
        suffix = '"acceptance_criteria":["/ping responds"]}'
        planner_calls = []

        async def planner(prompt, max_output_tokens, return_metadata):
            planner_calls.append((prompt, max_output_tokens))
            if len(planner_calls) == 1:
                return {"content": partial, "finish_reason": "length"}
            return {"content": suffix, "finish_reason": "stop"}

        gemini_calls = []

        async def gemini(prompt, max_output_tokens, return_metadata):
            gemini_calls.append(prompt)
            return {"content": "import discord\n", "finish_reason": "stop"}

        async def reviewer(**kwargs):
            return {"approved": True, "issues": []}

        await generate_discord_project(
            client_task="Створи Discord-бота.",
            groq_request=planner,
            planning_request=planner,
            code_request=gemini,
            review_request=reviewer,
            validate_project=lambda files, **kwargs: [],
            bot2=False,
            special_requirements="",
            max_task_length=5000,
        )

        self.assertEqual(len(planner_calls), 2)
        self.assertEqual(planner_calls[1][1], 900)
        self.assertIn("Попередній кінець JSON", planner_calls[1][0])
        self.assertEqual(len(gemini_calls), 1)
        self.assertIn("Build command handler", gemini_calls[0])

    async def test_repeated_groq_plan_truncation_fails_closed_before_gemini(self):
        planner_calls = []
        gemini_calls = []

        async def truncated_planner(prompt, max_output_tokens, return_metadata):
            planner_calls.append(prompt)
            return {
                "content": '{"summary":"still incomplete","features":[',
                "finish_reason": "length",
            }

        async def forbidden_gemini(*args, **kwargs):
            gemini_calls.append(args)
            raise AssertionError("Gemini must not run after repeated Groq truncation")

        with self.assertRaisesRegex(RuntimeError, "після 2 додаткових спроб"):
            await generate_discord_project(
                client_task="Створи Discord-бота.",
                groq_request=truncated_planner,
                planning_request=truncated_planner,
                code_request=forbidden_gemini,
                review_request=lambda **kwargs: {"approved": True, "issues": []},
                validate_project=lambda files, **kwargs: [],
                bot2=False,
                special_requirements="",
                max_task_length=5000,
            )

        self.assertEqual(len(planner_calls), 3)
        self.assertEqual(gemini_calls, [])


if __name__ == "__main__":
    unittest.main()
