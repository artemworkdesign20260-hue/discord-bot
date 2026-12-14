import unittest

from project_generation import generate_discord_project, _readme


class ProjectGenerationTests(unittest.IsolatedAsyncioTestCase):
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

    def test_readme_documents_zai_key_when_generated_code_uses_it(self):
        readme = _readme(
            "discord.py==2.7.1\\n",
            source='ZAI_API_KEY = os.getenv("ZAI_API_KEY")',
        )
        self.assertIn("ZAI_API_KEY", readme)
        self.assertIn("Z.ai", readme)

    def test_bot2_readme_uses_health_endpoint_instead_of_root(self):
        readme = _readme("discord.py==2.7.1\\n", bot2=True)
        self.assertIn("GET /health повертає", readme)
        self.assertNotIn("GET / повертає", readme)

    def test_regular_bot_readme_keeps_root_health_endpoint(self):
        readme = _readme("discord.py==2.7.1\\n", bot2=False)
        self.assertIn("GET / повертає", readme)


    async def test_long_special_requirements_are_rejected_without_silent_truncation(self):
        calls = []

        async def fake_provider_request(prompt, max_output_tokens, return_metadata):
            calls.append(prompt)
            return {"content": "unused", "finish_reason": "stop"}

        with self.assertRaisesRegex(ValueError, "не обрізатиме вимоги мовчки"):
            await generate_discord_project(
                client_task="Створи Discord-бота.",
                groq_request=fake_provider_request,
                validate_project=lambda files, bot2, require_discord: [],
                bot2=False,
                special_requirements="x" * 501,
                max_task_length=12000,
            )
        self.assertEqual(calls, [])

    async def test_bot2_long_special_requirements_are_rejected(self):
        calls = []

        async def fake_provider_request(prompt, max_output_tokens, return_metadata):
            calls.append(prompt)
            return {"content": "unused", "finish_reason": "stop"}

        with self.assertRaisesRegex(ValueError, r"4501 > 4500"):
            await generate_discord_project(
                client_task="Створи Discord-бота.",
                groq_request=fake_provider_request,
                validate_project=lambda files, bot2, require_discord: [],
                bot2=True,
                special_requirements="x" * 4501,
                max_task_length=12000,
            )
        self.assertEqual(calls, [])

    async def test_long_task_is_rejected_without_silent_truncation(self):
        calls = []

        async def fake_groq_request(prompt, max_output_tokens, return_metadata):
            calls.append(prompt)
            return {"content": "unused", "finish_reason": "stop"}

        with self.assertRaisesRegex(ValueError, "не обрізатиме вимоги мовчки"):
            await generate_discord_project(
                client_task="x" * 5001,
                groq_request=fake_groq_request,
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
            raise RuntimeError("temporary AI provider continuation failure")

        with self.assertRaisesRegex(RuntimeError, "не зміг продовжити"):
            await generate_discord_project(
                client_task="Створи Discord-бота.",
                groq_request=failing_continuation,
                validate_project=lambda files, bot2, require_discord: [],
                bot2=False,
                special_requirements="",
                max_task_length=12000,
            )

        self.assertEqual(len(calls), 2)

    async def test_provider_continuation_preserves_leading_python_indentation(self):
        responses = [
            {
                "content": (
                    "import discord\n"
                    "from discord.ext import commands\n"
                    "bot = commands.Bot(command_prefix='!', intents=discord.Intents.default())\n"
                    "async def on_ready():"
                ),
                "finish_reason": "length",
            },
            {
                "content": "    print('ready')\n",
                "finish_reason": "stop",
            },
        ]
        async def fake_provider_request(prompt, max_output_tokens, return_metadata):
            return responses.pop(0)

        files = await generate_discord_project(
            client_task="Створи простого Discord-бота.",
            groq_request=fake_provider_request,
            validate_project=lambda files, bot2, require_discord: [],
            bot2=False,
            special_requirements="",
            max_task_length=12000,
        )

        self.assertIn("\n    print('ready')", files["main.py"])
        self.assertNotIn("\nprint('ready')", files["main.py"])


    async def test_provider_continuation_is_joined_with_real_newlines(self):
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
                    "@bot.event\n"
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

        files = await generate_discord_project(
            client_task="Створи простого Discord-бота.",
            groq_request=fake_groq_request,
            validate_project=lambda files, bot2, require_discord: [],
            bot2=False,
            special_requirements="",
            max_task_length=12000,
        )

        self.assertEqual(len(calls), 2)
        self.assertIn("\n@bot.event", files["main.py"])
        self.assertNotIn("\\n@bot.event", files["main.py"])
        self.assertIn(".env\n", files[".gitignore"])
        self.assertIn("__pycache__/\n", files[".gitignore"])
        self.assertNotIn("\\n", files[".gitignore"])


    async def test_empty_continuation_discards_candidate_and_restarts_generation(self):
        valid_source = (
            "import discord" + chr(10)
            + "from discord.ext import commands" + chr(10)
            + "bot = commands.Bot(command_prefix='!', intents=discord.Intents.default())"
        )
        responses = [
            {"content": valid_source, "finish_reason": "length"},
            {"content": "", "finish_reason": "stop"},
            {"content": valid_source, "finish_reason": "stop"},
        ]
        calls = []

        async def fake_provider_request(prompt, max_output_tokens, return_metadata):
            calls.append(prompt)
            return responses.pop(0)

        files = await generate_discord_project(
            client_task="Створи простого Discord-бота.",
            groq_request=fake_provider_request,
            validate_project=lambda files, bot2, require_discord: [],
            bot2=False,
            special_requirements="",
            max_task_length=12000,
        )

        self.assertEqual(len(calls), 3)
        self.assertEqual(files["main.py"], valid_source)


    async def test_non_stop_finish_reason_rejects_candidate_before_validation(self):
        validated = []
        async def filtered_provider(prompt, max_output_tokens, return_metadata):
            return {
                "content": "import discord\nfrom discord.ext import commands\n",
                "finish_reason": "content_filter",
            }

        with self.assertRaisesRegex(RuntimeError, "не опубліковано"):
            await generate_discord_project(
                client_task="Створи Discord-бота.",
                groq_request=filtered_provider,
                validate_project=lambda *args, **kwargs: validated.append(True) or [],
                bot2=False,
                special_requirements="",
                max_task_length=12000,
            )
        self.assertEqual(validated, [])

    async def test_non_stop_finish_reason_rejects_continuation(self):
        calls = []
        async def provider(prompt, max_output_tokens, return_metadata):
            calls.append(prompt)
            if len(calls) == 1:
                return {
                    "content": "import discord\nfrom discord.ext import commands\n",
                    "finish_reason": "length",
                }
            return {
                "content": "bot = None",
                "finish_reason": "content_filter",
            }

        with self.assertRaisesRegex(RuntimeError, "продовження"):
            await generate_discord_project(
                client_task="Створи Discord-бота.",
                groq_request=provider,
                validate_project=lambda *args, **kwargs: [],
                bot2=False,
                special_requirements="",
                max_task_length=12000,
            )
        self.assertEqual(len(calls), 2)


    async def test_generation_prompt_has_one_consistent_locked_ready_lifecycle(self):
        prompts = []
        source = (
            "import discord\\n"
            "from discord.ext import commands\\n"
            "bot = commands.Bot(command_prefix='!', intents=discord.Intents.default())"
        )

        async def fake_provider_request(prompt, max_output_tokens, return_metadata):
            prompts.append(prompt)
            return {"content": source, "finish_reason": "stop"}

        await generate_discord_project(
            client_task="Створи простого Discord-бота.",
            groq_request=fake_provider_request,
            validate_project=lambda files, bot2, require_discord: [],
            bot2=False,
            special_requirements="",
            max_task_length=12000,
        )

        self.assertEqual(len(prompts), 1)
        prompt = prompts[0]
        self.assertEqual(prompt.count("async on_resumed через @bot.event"), 1)
        self.assertIn("тільки всередині\\nasync with guild_sync_lock:", prompt)
        self.assertIn("async with guild_sync_lock:", prompt)
        self.assertNotIn(
            "discord_ready = commands_synced; не позначай бота готовим",
            prompt,
        )



    async def test_generation_prompt_has_one_consistent_locked_ready_lifecycle(self):
        prompts = []
        source = (
            "import discord" + chr(10)
            + "from discord.ext import commands" + chr(10)
            + "bot = commands.Bot(command_prefix='!', intents=discord.Intents.default())"
        )

        async def fake_provider_request(prompt, max_output_tokens, return_metadata):
            prompts.append(prompt)
            return {"content": source, "finish_reason": "stop"}

        await generate_discord_project(
            client_task="Створи простого Discord-бота.",
            groq_request=fake_provider_request,
            validate_project=lambda files, bot2, require_discord: [],
            bot2=False,
            special_requirements="",
            max_task_length=12000,
        )

        self.assertEqual(len(prompts), 1)
        prompt = prompts[0]
        self.assertEqual(prompt.count("async on_resumed через @bot.event"), 1)
        self.assertIn("тільки всередині", prompt)
        self.assertIn("async with guild_sync_lock:", prompt)
        self.assertNotIn(
            "discord_ready = commands_synced; не позначай бота готовим",
            prompt,
        )



if __name__ == "__main__":
    unittest.main()
