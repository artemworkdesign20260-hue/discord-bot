import unittest

from project_generation import generate_discord_project


class ProjectGenerationTests(unittest.IsolatedAsyncioTestCase):
    async def test_groq_continuation_is_joined_with_real_newlines(self):
        responses = [
            {
                "content": (
                    "import os\\n"
                    "import asyncio\\n"
                    "import discord\\n"
                    "from discord.ext import commands\\n"
                    "from aiohttp import web\\n"
                    "bot = commands.Bot(command_prefix='!', intents=discord.Intents.default())"
                ),
                "finish_reason": "length",
            },
            {
                "content": (
                    "@bot.event\\n"
                    "async def on_ready():\\n"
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
        self.assertIn("\\n@bot.event", files["main.py"])
        self.assertNotIn("\\\\n@bot.event", files["main.py"])


if __name__ == "__main__":
    unittest.main()
