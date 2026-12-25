import ast
import asyncio
import re
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from pathlib import Path


def load_validator():
    source = Path(__file__).resolve().parents[1].joinpath("main.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    function = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "validate_generated_project"
    )
    isolated = ast.Module(body=[function], type_ignores=[])
    import sys
    namespace = {"ast": ast, "re": re, "sys": sys}
    exec(compile(isolated, "main.py", "exec"), namespace)
    return namespace["validate_generated_project"]


validate_generated_project = load_validator()


VALID_DISCORD_MAIN = '''
import os
import sys
import asyncio
import discord
from discord.ext import commands
from discord import app_commands
from aiohttp import web

PORT = int(os.getenv("PORT", "10000"))
intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)
discord_ready = False
commands_synced = False

async def sync_guild_commands(guild):
    bot.tree.copy_global_to(guild=guild)
    synced = await bot.tree.sync(guild=guild)
    if not synced:
        raise RuntimeError("No slash commands were synchronized")
    expected_names = {command.name for command in bot.tree.get_commands(guild=guild)}
    synced_names = {command.name for command in synced}
    if expected_names != synced_names:
        raise RuntimeError("Discord slash command registration mismatch")
    return len(synced)

@bot.event
async def on_ready():
    global discord_ready, commands_synced
    for guild in bot.guilds:
        await sync_guild_commands(guild)
    commands_synced = True
    discord_ready = True

@bot.event
async def on_resumed():
    global discord_ready
    discord_ready = commands_synced

@bot.event
async def on_guild_join(guild):
    await sync_guild_commands(guild)

@bot.event
async def on_disconnect():
    global discord_ready
    discord_ready = False

async def health_handler(request):
    return web.json_response({
        "status": "ok",
        "discord_ready": discord_ready,
        "bot_id": bot.user.id if bot.user else None,
        "guild_count": len(bot.guilds),
    })

async def start_health_server():
    app = web.Application()
    app.router.add_get("/", health_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

async def main():
    await start_health_server()
    await bot.start(os.getenv("DISCORD_TOKEN"))

def normalize_count(value):
    return max(0, min(int(value), 100))

def clear_messages(count):
    return normalize_count(count)

@bot.tree.command(name="count")
async def count_command(interaction: discord.Interaction, count: int):
    clear_messages(count)

def unrelated_status_helper():
    return "ready"

@bot.tree.command(name="status")
async def status_command(interaction: discord.Interaction):
    await interaction.response.send_message(unrelated_status_helper())

def app_status_helper():
    return "app-ready"

@app_commands.command(name="app-status")
async def app_status_command(interaction: discord.Interaction):
    await interaction.response.send_message(app_status_helper())
bot.tree.add_command(app_status_command)

def discord_app_status_helper():
    return "discord-app-ready"

@discord.app_commands.command(name="discord-app-status")
async def discord_app_status_command(interaction: discord.Interaction):
    await interaction.response.send_message(discord_app_status_helper())
bot.tree.add_command(discord_app_status_command)

def hybrid_status_helper():
    return "hybrid-ready"

@bot.hybrid_command(name="hybrid-status")
async def hybrid_status_command(ctx):
    await ctx.send(hybrid_status_helper())

def test_app_status_command():
    assert app_status_helper() == "app-ready"

def test_hybrid_status_command():
    assert hybrid_status_helper() == "hybrid-ready"

def test_discord_app_status_command():
    assert discord_app_status_helper() == "discord-app-ready"

def test_status_command():
    assert unrelated_status_helper() == "ready"

def test_count_command():
    assert clear_messages(5) == 5

def test_normalize_count():
    assert normalize_count(5) == 5
    assert normalize_count(-1) == 0
    assert normalize_count(101) == 100

def run_self_tests():
    assert bot is not None
    assert callable(health_handler)
    assert callable(main)
    test_normalize_count()
    test_count_command()
    test_status_command()
    test_app_status_command()
    test_hybrid_status_command()
    test_discord_app_status_command()

if __name__ == "__main__":
    if "--self-test" in sys.argv:
        run_self_tests()
    else:
        asyncio.run(main())
'''


class GeneratedProjectValidationTests(unittest.TestCase):
    def valid_files(self):
        return {
            "main.py": VALID_DISCORD_MAIN,
            "requirements.txt": "discord.py==2.7.1\naiohttp==3.14.5\n",
            "README.md": "# Discord bot\n\nEnvironment variables: DISCORD_TOKEN\n\nSelf-test: python main.py --self-test.\n",
        }

    def bot2_files(self, database_driver):
        files = self.valid_files()
        files["README.md"] = (
            "# Discord Bot 2\n\n"
            "Environment variables: DISCORD_TOKEN, DATABASE_URL, "
            "BOT2_MIN_GUILD_MEMBERS.\n"
            "PostgreSQL storage, moderator setup, and Render deployment.\n"
            "Self-test: python main.py --self-test.\n"
        )
        files["main.py"] = files["main.py"].replace(
            "import os\nimport sys\n",
            "import os\nimport sys\nimport " + database_driver + "\n",
        )
        files["main.py"] = files["main.py"].replace(
            "intents = discord.Intents.default()\n",
            "intents = discord.Intents.default()\nintents.message_content = True\n",
        )
        files["main.py"] = files["main.py"].replace(
            'app.router.add_get("/", health_handler)',
            'app.router.add_get("/", health_handler)\n    app.router.add_get("/health", health_handler)',
        )
        extra = (
            "\nBOT2_MIN_GUILD_MEMBERS = 500\n"
            'PROJECT_TYPE = "Discord bot"\n'
            'MODERATOR_APPROVAL = "moderator approval"\n'
            'EUROPE_PRIORITY = "European"\n'
            'DEDUPLICATION = "duplicate"\n'
            'DATABASE_URL = os.getenv("DATABASE_URL")\n'
            "@bot.event\n"
            "async def on_message(message):\n"
            "    process_lead(message.content, str(message.id), set(), len(message.guild.members), set())\n"
        )
        extra += (
            "def classify_lead(text):\n"
            "    return 'discord bot' in text.casefold()\n"
            "def is_duplicate_lead(lead_key, existing_keys):\n"
            "    return lead_key in existing_keys\n"
            "def meets_minimum_member_filter(member_count, minimum=None):\n"
            "    return member_count >= (minimum or BOT2_MIN_GUILD_MEMBERS)\n"
            "def is_authorized_moderator(user_id, role_ids, moderator_user_ids, moderator_role_ids, is_guild_admin=False):\n"
            "    return is_guild_admin or user_id in moderator_user_ids or bool(set(role_ids) & set(moderator_role_ids))\n"
            "def process_lead(text, lead_key, existing_keys, member_count, role_ids):\n"
            "    return (classify_lead(text), is_duplicate_lead(lead_key, existing_keys), meets_minimum_member_filter(member_count), is_authorized_moderator(1, role_ids, {1}, set()))\n"
            "def test_lead_classification():\n"
            "    assert classify_lead('discord bot request')\n"
            "def test_deduplication():\n"
            "    assert is_duplicate_lead('lead-1', {'lead-1'})\n"
            "def test_minimum_member_filter():\n"
            "    assert meets_minimum_member_filter(500)\n"
            "def test_moderator_authorization():\n"
            "    assert is_authorized_moderator(1, [], {1}, set())\n"
            "def run_self_tests():\n"
            "    test_lead_classification()\n"
            "    test_deduplication()\n"
            "    test_minimum_member_filter()\n"
            "    test_moderator_authorization()\n"
            "    test_normalize_count()\n"
        )
        files["main.py"] = files["main.py"].replace(
            'if __name__ == "__main__":\n    asyncio.run(main())',
            'if __name__ == "__main__":\n'
            '    if "--self-test" in sys.argv:\n'
            '        run_self_tests()\n'
            '    else:\n'
            '        asyncio.run(main())',
        )
        if database_driver == "asyncpg":
            extra += (
                "async def connect_database():\n"
                "    return await asyncpg.create_pool(DATABASE_URL)\n"
            )
            files["requirements.txt"] += "asyncpg==0.31.0\n"
        else:
            extra += (
                "def connect_database():\n"
                "    return sqlite3.connect(DATABASE_URL)\n"
            )
        files["main.py"] = files["main.py"].replace(
            "async def main():",
            extra + "\nasync def main():",
        )
        files["main.py"] = files["main.py"].replace(
            "def run_self_tests():\n"
            "    assert bot is not None\n"
            "    assert callable(health_handler)\n"
            "    assert callable(main)\n"
            "    test_normalize_count()",
            "def run_self_tests():\n"
            "    assert bot is not None\n"
            "    assert callable(health_handler)\n"
            "    assert callable(main)\n"
            "    test_lead_classification()\n"
            "    test_deduplication()\n"
            "    test_minimum_member_filter()\n"
            "    test_moderator_authorization()\n"
            "    test_normalize_count()",
        )
        files["main.py"] = files["main.py"].replace(
            "    test_status_command()\n",
            "    test_status_command()\n"
            "    test_lead_classification()\n"
            "    test_deduplication()\n"
            "    test_minimum_member_filter()\n"
            "    test_moderator_authorization()\n",
        )
        return files

    def test_accepts_minimal_wired_discord_project(self):
        self.assertEqual(validate_generated_project(self.valid_files(), require_discord=True), [])

    def test_rejects_command_test_that_only_covers_another_command(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def test_count_command():\n    assert clear_messages(5) == 5",
            "def test_count_command():\n    assert unrelated_status_helper() == 'ready'",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "має через assert перевіряти кожен production helper" in error
            and "count_command()" in error
            for error in errors
        ))

    def test_rejects_command_test_that_skips_one_of_multiple_direct_helpers(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "    clear_messages(count)",
            "    clear_messages(count)\n    unrelated_status_helper()",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "test_count_command()" in error
            and "unrelated_status_helper" in error
            for error in errors
        ))

    def test_rejects_discarded_command_helper_call_outside_assert(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def test_count_command():\n    assert clear_messages(5) == 5",
            "def test_count_command():\n"
            "    clear_messages(5)\n"
            "    assert unrelated_status_helper() == 'ready'",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "має через assert перевіряти кожен production helper" in error
            and "count_command()" in error
            for error in errors
        ))

    def test_rejects_slash_command_without_testable_local_helper(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "    clear_messages(count)",
            '    await interaction.response.send_message("count received")',
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "count_command()" in error
            and "helper-функцію" in error
            for error in errors
        ))

    def test_rejects_missing_command_specific_self_test(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def test_count_command():\n    assert clear_messages(5) == 5\n\n",
            "",
        ).replace(
            "    test_count_command()\n",
            "",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "count_command()" in error and "test_count_command()" in error
            for error in errors
        ))

    def test_rejects_discord_token_required_at_module_import(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            'PORT = int(os.getenv("PORT", "10000"))',
            'TOKEN = os.getenv("DISCORD_TOKEN")\n'
            'if not TOKEN:\n'
            '    raise RuntimeError("Missing Discord token")\n\n'
            'PORT = int(os.getenv("PORT", "10000"))',
        )
        self.assertTrue(any(
            "не повинен вимагати DISCORD_TOKEN під час імпорту" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_discord_token_in_function_default_evaluated_at_import(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "async def main():",
            'async def main(token=os.getenv("DISCORD_TOKEN")):',
        )
        self.assertTrue(any(
            "не повинен вимагати DISCORD_TOKEN під час імпорту" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_inverted_main_module_guard(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            'if __name__ == "__main__":',
            'if __name__ != "__main__":',
        )
        self.assertTrue(any(
            "python main.py --self-test" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_unconditional_main_start_after_self_test_branch(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            '    else:\n        asyncio.run(main())',
            '    asyncio.run(main())',
        )
        self.assertTrue(any(
            "взаємовиключними" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_unconditional_main_start_after_main_guard(self):
        files = self.valid_files()
        files["main.py"] += "\nasyncio.run(main())\n"
        self.assertTrue(any(
            "взаємовиключними" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_self_test_without_exact_normal_startup_else(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            '    else:\n        asyncio.run(main())',
            '    else:\n        print("normal startup missing")',
        )
        self.assertTrue(any(
            "взаємовиключними" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_discord_project_without_self_tests(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def test_normalize_count():\n"
            "    assert normalize_count(5) == 5\n"
            "    assert normalize_count(-1) == 0\n"
            "    assert normalize_count(101) == 100\n",
            "",
        ).replace(
            "def run_self_tests():\n"
            "    assert bot is not None\n"
            "    assert callable(health_handler)\n"
            "    assert callable(main)\n"
            "    test_normalize_count()\n",
            "",
        )
        self.assertTrue(any("test_*()" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_self_test_that_starts_the_gateway(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def test_normalize_count():",
            "def test_normalize_count():\n    main()",
        )
        self.assertTrue(any("не може запускати Gateway" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_self_test_that_starts_network_client(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def test_normalize_count():",
            "def test_normalize_count():\n    bot.start('token')",
        )
        self.assertTrue(any("не може запускати Gateway" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_self_test_without_assertions(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "    assert normalize_count(5) == 5\n",
            "    normalize_count(5)\n",
        ).replace(
            "    assert normalize_count(-1) == 0\n",
            "    normalize_count(-1)\n",
        ).replace(
            "    assert normalize_count(101) == 100\n",
            "    normalize_count(101)\n",
        )
        self.assertTrue(any("assert-перевірки" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_self_test_return_before_assertions(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def test_normalize_count():\n",
            "def test_normalize_count():\n"
            "    return\n",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "до виконання assert-перевірок" in error for error in errors
        ), errors)

    def test_rejects_self_test_assertion_hidden_in_unreachable_branch(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "    assert normalize_count(5) == 5\n"
            "    assert normalize_count(-1) == 0\n"
            "    assert normalize_count(101) == 100",
            "    if False:\n"
            "        assert normalize_count(5) == 5\n"
            "        assert normalize_count(-1) == 0\n"
            "        assert normalize_count(101) == 100",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "верхньому рівні функції" in error or "вкладених блоках" in error
            for error in errors
        ), errors)

    def test_rejects_self_test_assertion_weakened_by_conditional_expression(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "    assert normalize_count(5) == 5",
            "    assert normalize_count(5) == 5 if False else True",
        )
        self.assertTrue(any(
            "Кожен assert" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_self_test_assertion_weakened_by_boolean_short_circuit(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "assert normalize_count(5) == 5",
            "assert normalize_count(5) == 5 or True",
        )
        self.assertTrue(any(
            "безпосередньо порівнювати результат" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_accepts_direct_truthy_project_helper_assertion(self):
        files = self.bot2_files("asyncpg")
        self.assertEqual(validate_generated_project(files, require_discord=True), [])

    def test_rejects_truthy_assertion_on_async_project_helper(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def test_normalize_count():",
            "async def fetch_remote_value():\n    return True\n\n"
            "def test_normalize_count():\n    assert fetch_remote_value()",
        )
        self.assertTrue(any(
            "реальну функцію проєкту" in error
            or "безпосередньо порівнювати результат" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_self_test_assertion_comparing_helper_to_itself(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "assert normalize_count(5) == 5",
            "assert normalize_count(5) == normalize_count(5)",
        )
        self.assertTrue(any(
            "безпосередньо порівнювати результат" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_nested_helper_call_in_self_test_assertion(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "assert normalize_count(5) == 5",
            "assert bool(normalize_count(5)) == True",
        )
        self.assertTrue(any(
            "безпосередньо порівнювати результат" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_accepts_production_logic_passed_as_callback_to_reachable_helper(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "async def clear_messages(count):\n    return normalize_count(count)",
            "def callback(value):\n    return value\n"
            "def on_callback(callback, value):\n    return callback(value)\n"
            "async def clear_messages(count):\n"
            "    return on_callback(normalize_count, count)",
        )
        self.assertEqual(validate_generated_project(files, require_discord=True), [])

    def test_tracks_multiple_callbacks_passed_to_same_reachable_helper(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "async def clear_messages(count):\n    return normalize_count(count)",
            "def normalize_alternate(value):\n    return value\n"
            "def on_callback(callback, value):\n    return callback(value)\n"
            "async def clear_messages(count):\n"
            "    on_callback(normalize_count, count)\n"
            "    return on_callback(normalize_alternate, count)",
        )
        self.assertEqual(validate_generated_project(files, require_discord=True), [])

    def test_accepts_production_logic_reached_through_local_function_alias(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "async def clear_messages(count):\n    return normalize_count(count)",
            "normalize_count_alias = normalize_count\n"
            "async def clear_messages(count):\n    return normalize_count_alias(count)",
        )
        self.assertEqual(validate_generated_project(files, require_discord=True), [])

    def test_rejects_production_logic_only_referenced_in_unreachable_branch(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "async def clear_messages(count):\n    return normalize_count(count)",
            "async def clear_messages(count):\n"
            "    if False:\n        return normalize_count(count)\n"
            "    return count",
        )
        self.assertTrue(any(
            "функцію, яка також використовується робочою логікою" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_assertion_unrelated_to_project_logic(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "    assert normalize_count(5) == 5",
            "    normalize_count(5)\n    assert True",
        )
        self.assertTrue(any("Кожен assert" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_assertion_on_unrelated_helper_after_discarded_production_call(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def test_normalize_count():",
            "def unrelated_helper():\n    return True\n\ndef test_normalize_count():",
        ).replace(
            "    assert normalize_count(5) == 5",
            "    normalize_count(5)\n    assert unrelated_helper()",
        )
        self.assertTrue(any(
            "використовується робочою логікою" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_self_test_that_does_not_call_project_logic(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "    assert normalize_count(5) == 5\n",
            "    assert 5 == 5\n",
        ).replace(
            "    assert normalize_count(-1) == 0\n",
            "",
        ).replace(
            "    assert normalize_count(101) == 100\n",
            "",
        )
        self.assertTrue(any("реальну функцію проєкту" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_async_self_test_function(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def test_normalize_count():",
            "async def test_normalize_count():",
        )
        self.assertTrue(any("має бути синхронною функцією" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_async_self_test_runner(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def run_self_tests():",
            "async def run_self_tests():",
        )
        self.assertTrue(any("run_self_tests() має бути синхронною" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_self_test_runner_that_starts_the_gateway(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "    assert callable(main)\n",
            "    assert callable(main)\n    main()\n",
        )
        self.assertTrue(any(
            "run_self_tests()" in error and "Gateway" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_self_test_runner_that_skips_a_test(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "    test_normalize_count()\n",
            "    pass\n",
        )
        self.assertTrue(any("запускати всі self-test" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_runner_that_only_calls_tests_inside_nested_function(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def run_self_tests():\n"
            "    assert bot is not None\n"
            "    assert callable(health_handler)\n"
            "    assert callable(main)\n"
            "    test_normalize_count()",
            "def run_self_tests():\n"
            "    assert bot is not None\n"
            "    assert callable(health_handler)\n"
            "    assert callable(main)\n"
            "    def never_executed():\n"
            "        test_normalize_count()",
        )
        self.assertTrue(any(
            "запускати всі self-test" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_cli_self_test_branch_hidden_inside_nested_function(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            'if __name__ == "__main__":\n'
            '    if "--self-test" in sys.argv:\n'
            '        run_self_tests()\n'
            '    else:\n'
            '        asyncio.run(main())',
            'if __name__ == "__main__":\n'
            '    def hidden_cli():\n'
            '        if "--self-test" in sys.argv:\n'
            '            run_self_tests()\n'
            '    asyncio.run(main())',
        )
        self.assertTrue(any(
            "python main.py --self-test" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_inverted_self_test_flag_condition(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            '"--self-test" in sys.argv',
            '"--self-test" not in sys.argv',
        )
        self.assertTrue(any(
            "python main.py --self-test" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_self_test_flag_mentioned_in_unrelated_boolean_condition(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            '"--self-test" in sys.argv',
            'False and "--self-test" in sys.argv',
        )
        self.assertTrue(any(
            "python main.py --self-test" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_discord_readme_without_self_test_command(self):
        files = self.valid_files()
        files["README.md"] = "# Discord bot\n\nEnvironment variables: DISCORD_TOKEN\n"
        self.assertTrue(any("--self-test" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_self_test_that_starts_discord_gateway(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "        run_self_tests()\n",
            "        run_self_tests()\n        asyncio.run(main())\n",
        )
        self.assertTrue(any("не може запускати Gateway" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_blocking_bot_run_instead_of_async_start(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "await bot.start(os.getenv(\"DISCORD_TOKEN\"))",
            "bot.run(os.getenv(\"DISCORD_TOKEN\"))",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("await bot.start(token)" in error for error in errors))

    def test_rejects_missing_health_server_start(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "    await start_health_server()",
            "    pass",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("await start_health_server()" in error for error in errors))

    def test_rejects_health_server_start_after_gateway(self):
        files = self.valid_files()
        before = (
            "    await start_health_server()" + chr(10)
            + '    await bot.start(os.getenv("DISCORD_TOKEN"))'
        )
        after = (
            '    await bot.start(os.getenv("DISCORD_TOKEN"))' + chr(10)
            + "    await start_health_server()"
        )
        files["main.py"] = files["main.py"].replace(before, after)
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("раніше за" in error for error in errors))

    def test_rejects_missing_asyncio_main_entrypoint(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "asyncio.run(main())",
            "pass",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("asyncio.run(main())" in error for error in errors))


    def test_bot2_rejects_sqlite_as_the_only_production_storage(self):
        errors = validate_generated_project(
            self.bot2_files("sqlite3"),
            bot2=True,
            require_discord=True,
        )
        self.assertTrue(any("PostgreSQL-клієнт" in error for error in errors))
        self.assertTrue(any("DATABASE_URL" in error for error in errors))

    def test_bot2_rejects_missing_health_route(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            '    app.router.add_get("/health", health_handler)\n',
            "",
        )
        errors = validate_generated_project(
            files,
            bot2=True,
            require_discord=True,
        )
        self.assertTrue(any("маршруті /health" in error for error in errors))

    def test_bot2_rejects_missing_self_test_coverage(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "def test_lead_classification():",
            "def lead_test_removed():",
        )
        errors = validate_generated_project(
            files,
            bot2=True,
            require_discord=True,
        )
        self.assertTrue(any("self-test test_lead_classification" in error for error in errors))

    def test_bot2_rejects_self_test_without_cli_flag(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace("--self-test", "--run-checks")
        errors = validate_generated_project(
            files,
            bot2=True,
            require_discord=True,
        )
        self.assertTrue(any("--self-test" in error for error in errors))

    def test_bot2_rejects_self_test_runner_called_outside_cli_branch(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "run_self_tests()\n",
            "print('self-test')\n",
            1,
        )
        files["main.py"] += "\ndef unrelated():\n    run_self_tests()\n"
        errors = validate_generated_project(
            files,
            bot2=True,
            require_discord=True,
        )
        self.assertTrue(any("main entrypoint" in error for error in errors))

    def test_bot2_rejects_self_test_function_without_assertions(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    assert classify_lead('discord bot request')",
            "    pass",
        )
        errors = validate_generated_project(
            files,
            bot2=True,
            require_discord=True,
        )
        self.assertTrue(any("assert-перевірки" in error for error in errors))

    def test_bot2_rejects_incomplete_readme_configuration(self):
        files = self.bot2_files("asyncpg")
        files["README.md"] = (
            "# Discord Bot\n\nEnvironment variables: DISCORD_TOKEN\n"
        )
        errors = validate_generated_project(
            files,
            bot2=True,
            require_discord=True,
        )
        self.assertTrue(any("DATABASE_URL" in error for error in errors))
        self.assertTrue(any("BOT2_MIN_GUILD_MEMBERS" in error for error in errors))
        self.assertTrue(any("moderator setup" in error for error in errors))
        self.assertTrue(any("Render deployment" in error for error in errors))

    def test_bot2_accepts_a_real_asyncpg_connection(self):
        self.assertEqual(
            validate_generated_project(
                self.bot2_files("asyncpg"),
                bot2=True,
                require_discord=True,
            ),
            [],
        )

    def test_bot2_rejects_postgres_connection_with_hardcoded_url(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "asyncpg.create_pool(DATABASE_URL)",
            'asyncpg.create_pool("postgresql://localhost/test")',
        )
        errors = validate_generated_project(
            files,
            bot2=True,
            require_discord=True,
        )
        self.assertTrue(any("DATABASE_URL" in error for error in errors))

    def test_bot2_accepts_direct_database_url_environment_lookup(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "asyncpg.create_pool(DATABASE_URL)",
            'asyncpg.create_pool(os.getenv("DATABASE_URL"))',
        )
        self.assertEqual(
            validate_generated_project(
                files,
                bot2=True,
                require_discord=True,
            ),
            [],
        )

    def test_accepts_standard_library_import_without_requirement(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace("import asyncio\n", "import asyncio\nimport zoneinfo\n")
        self.assertEqual(validate_generated_project(files, require_discord=True), [])

    def test_rejects_unknown_third_party_import_without_requirement(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace("import asyncio\n", "import asyncio\nimport unknown_unlisted_package\n")
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("unknown_unlisted_package" in error for error in errors))

    def test_accepts_known_third_party_import_when_declared(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace("import asyncio\n", "import asyncio\nimport requests\n")
        files["requirements.txt"] += "requests==2.32.5\n"
        self.assertEqual(validate_generated_project(files, require_discord=True), [])

    def test_rejects_missing_discord_dependency(self):
        files = self.valid_files()
        files["requirements.txt"] = "aiohttp\n"
        self.assertTrue(any("discord.py" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_project_without_discord_import(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace("import discord\n", "").replace("from discord.ext import commands\n", "")
        self.assertTrue(any("не імпортує" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_project_without_discord_token(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace('os.getenv("DISCORD_TOKEN")', '"placeholder"')
        self.assertTrue(any("DISCORD_TOKEN" in error for error in validate_generated_project(files, require_discord=True)))

    def test_accepts_aliased_os_for_discord_token(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace("import os\n", "import os as operating_system\n").replace('os.getenv("DISCORD_TOKEN")', 'operating_system.getenv("DISCORD_TOKEN")')
        self.assertEqual(validate_generated_project(files, require_discord=True), [])

    def test_accepts_imported_getenv_for_discord_token(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace("import os\n", "from os import getenv as read_env\n").replace('os.getenv("DISCORD_TOKEN")', 'read_env("DISCORD_TOKEN")')
        self.assertEqual(validate_generated_project(files, require_discord=True), [])

    def test_rejects_project_without_gateway_start(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace('await bot.start(os.getenv("DISCORD_TOKEN"))', 'print("not started")')
        self.assertTrue(any("Gateway" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_project_without_readiness_handler(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace("async def on_ready():", "async def ready_callback():")
        self.assertTrue(any("готовності" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_project_without_health_readiness(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace("discord_ready", "connected_flag").replace("health_handler", "status_handler")
        self.assertTrue(any("discord_ready" in error for error in validate_generated_project(files, require_discord=True)))


    def test_rejects_on_ready_without_setting_discord_ready(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace("    discord_ready = True\n", "    print('connected')\n")
        self.assertTrue(any("on_ready()" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_on_disconnect_without_resetting_readiness(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace("    discord_ready = False\n\nasync def health_handler", "    print('disconnected')\n\nasync def health_handler")
        self.assertTrue(any("on_disconnect()" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_readiness_flag_without_initial_false(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace("discord_ready = False\n", "discord_ready = True\n", 1)
        self.assertTrue(any("явно ініціалізований False" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_missing_root_health_route(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace('app.router.add_get("/", health_handler)', "")
        self.assertTrue(any("кореневому шляху" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_health_payload_without_gateway_flag(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace('"discord_ready": discord_ready', '"connected": True')
        self.assertTrue(any("фактичний прапорець discord_ready" in error for error in validate_generated_project(files, require_discord=True)))


    def test_rejects_health_server_not_started_from_main(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace("await start_health_server()", "pass")
        self.assertTrue(any("Health HTTP server" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_health_server_only_in_setup_hook_event(self):
        files = self.valid_files()
        newline = chr(10)
        files["main.py"] = files["main.py"].replace(
            "async def main():",
            "@bot.event" + newline
            + "async def setup_hook():" + newline
            + "    await start_health_server()" + newline + newline
            + "async def main():",
        ).replace(
            "async def main():" + newline + "    await start_health_server()",
            "async def main():",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("setup_hook" in error for error in errors))
        self.assertTrue(any("Health HTTP server" in error for error in errors))

    def test_rejects_ready_flag_set_before_command_sync(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "discord_ready = True",
            "discord_ready = True" + chr(10) + "    await bot.tree.sync()",
        )
        self.assertTrue(any(
            "до завершення синхронізації" in error or "commands_synced" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_accepts_guild_command_sync_before_ready(self):
        files = self.valid_files()
        self.assertEqual(validate_generated_project(files, require_discord=True), [])

    def test_rejects_health_endpoint_without_bot_identity(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            '"bot_id": bot.user.id if bot.user else None,',
            "",
        )
        self.assertTrue(any("bot_id" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_health_endpoint_without_guild_count(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            '"guild_count": len(bot.guilds),',
            "",
        )
        self.assertTrue(any("guild_count" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_health_server_bound_to_localhost(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace('"0.0.0.0"', '"127.0.0.1"')
        self.assertTrue(any("Health HTTP server" in error for error in validate_generated_project(files, require_discord=True)))


    def test_rejects_ready_handler_without_global_readiness_declaration(self):
        files = self.valid_files()
        newline = chr(10)
        files["main.py"] = files["main.py"].replace(
            "async def on_ready():" + newline + "    global discord_ready, commands_synced",
            "async def on_ready():",
        )
        self.assertTrue(any("global discord_ready" in error for error in validate_generated_project(files, require_discord=True)))
    def test_rejects_missing_gateway_resume_handler(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "@bot.event\nasync def on_resumed():\n    global discord_ready\n    discord_ready = commands_synced\n",
            "",
        )
        self.assertTrue(any("on_resumed()" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_unconditional_ready_flag_after_gateway_resume(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "discord_ready = commands_synced",
            "discord_ready = True",
        )
        self.assertTrue(any("commands_synced" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_disconnect_handler_without_global_readiness_declaration(self):
        files = self.valid_files()
        newline = chr(10)
        files["main.py"] = files["main.py"].replace(
            "async def on_disconnect():" + newline + "    global discord_ready",
            "async def on_disconnect():",
        )
        self.assertTrue(any("global discord_ready" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_health_server_start_without_await(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace("await site.start()", "site.start()")
        self.assertTrue(any("Health HTTP server" in error for error in validate_generated_project(files, require_discord=True)))


    def test_rejects_blocking_bot_run_inside_async_main(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            'await bot.start(os.getenv("DISCORD_TOKEN"))',
            'bot.run(os.getenv("DISCORD_TOKEN"))',
        )
        self.assertTrue(any("main() має запускати Discord Gateway" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_unawaited_gateway_start(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            'await bot.start(os.getenv("DISCORD_TOKEN"))',
            'bot.start(os.getenv("DISCORD_TOKEN"))',
        )
        self.assertTrue(any("main() має запускати Discord Gateway" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_unguarded_asyncio_main_invocation(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            'if __name__ == "__main__":' + chr(10)
            + '    if "--self-test" in sys.argv:' + chr(10)
            + '        run_self_tests()' + chr(10)
            + '    else:' + chr(10)
            + '        asyncio.run(main())',
            'asyncio.run(main())',
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any('asyncio.run(main()) під if __name__' in error for error in errors))

    def test_rejects_direct_main_call_without_asyncio_entrypoint(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            'if __name__ == "__main__":' + chr(10)
            + '    if "--self-test" in sys.argv:' + chr(10)
            + '        run_self_tests()' + chr(10)
            + '    else:' + chr(10)
            + '        asyncio.run(main())',
            'main()',
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any('asyncio.run(main()) під if __name__' in error for error in errors))


    def test_rejects_all_discord_intents(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "discord.Intents.default()",
            "discord.Intents.all()",
        )
        self.assertTrue(any("discord.Intents.all()" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_all_intents_through_discord_module_alias(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "import discord\n",
            "import discord as d\n",
        ).replace(
            "discord.Intents.default()",
            "d.Intents.all()",
        )
        self.assertTrue(any("discord.Intents.all()" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_all_intents_through_imported_class_alias(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "import discord\n",
            "from discord import Intents as I\n",
        ).replace(
            "discord.Intents.default()",
            "I.all()",
        )
        self.assertTrue(any("discord.Intents.all()" in error for error in validate_generated_project(files, require_discord=True)))


    def test_rejects_message_content_without_privileged_intent(self):
        files = self.valid_files()
        newline = chr(10)
        files["main.py"] = files["main.py"].replace(
            "async def main():",
            "@bot.event" + newline
            + "async def on_message(message):" + newline
            + "    print(message.content)" + newline + newline
            + "async def main():",
        )
        self.assertTrue(any("intents.message_content" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_message_content_without_intent_when_handler_uses_msg_alias(self):
        for parameter in ("msg", "incoming_message"):
            with self.subTest(parameter=parameter):
                files = self.valid_files()
                newline = chr(10)
                files["main.py"] = files["main.py"].replace(
                    "async def main():",
                    "@bot.event" + newline
                    + f"async def on_message({parameter}):" + newline
                    + f"    print({parameter}.content)" + newline + newline
                    + "async def main():",
                )
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "intents.message_content" in error for error in errors
                ))


    def test_accepts_message_content_when_the_bot_intents_enable_it(self):
        files = self.valid_files()
        newline = chr(10)
        files["main.py"] = files["main.py"].replace(
            "intents = discord.Intents.default()",
            "intents = discord.Intents.default()" + newline + "intents.message_content = True",
        ).replace(
            "async def main():",
            "@bot.event" + newline
            + "async def on_message(message):" + newline
            + "    print(message.content)" + newline + newline
            + "async def main():",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertFalse(any("intents.message_content" in error for error in errors))

    def test_rejects_syntax_error(self):
        files = self.valid_files()
        files["main.py"] = "def broken(:\n"
        self.assertTrue(any("Синтаксична помилка" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_subprocess_import(self):
        files = self.valid_files()
        files["helpers.py"] = "import subprocess\n"
        self.assertTrue(any("subprocess" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_asyncio_create_subprocess_shell(self):
        files = self.valid_files()
        files["helpers.py"] = (
            "import asyncio\n"
            "async def run():\n"
            "    await asyncio.create_subprocess_shell('echo unsafe')\n"
        )
        self.assertTrue(any(
            "asyncio/process API" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_asyncio_create_subprocess_exec(self):
        files = self.valid_files()
        files["helpers.py"] = (
            "import asyncio as aio\n"
            "async def run():\n"
            "    await aio.create_subprocess_exec('echo', 'unsafe')\n"
        )
        self.assertTrue(any(
            "asyncio/process API" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_imported_asyncio_subprocess_alias(self):
        files = self.valid_files()
        files["helpers.py"] = (
            "from asyncio import create_subprocess_shell as launch\n"
            "async def run():\n"
            "    await launch('echo unsafe')\n"
        )
        self.assertTrue(any(
            "імпортований виклик запуску системних команд" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_event_loop_subprocess_api(self):
        files = self.valid_files()
        files["helpers.py"] = (
            "async def run(loop):\n"
            "    await loop.subprocess_exec(str, 'echo')\n"
        )
        self.assertTrue(any(
            "asyncio/process API" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_dynamic_eval(self):
        files = self.valid_files()
        files["helpers.py"] = "result = eval('1 + 1')\n"
        self.assertTrue(any("eval()" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_os_popen(self):
        files = self.valid_files()
        files["helpers.py"] = "import os\nos.popen('id')\n"
        self.assertTrue(any("os.popen()" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_os_process_function_imported_as_alias(self):
        files = self.valid_files()
        files["helpers.py"] = "from os import system as run_command\nrun_command('id')\n"
        self.assertTrue(any("небезпечних функцій запуску процесів" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_os_exec_function_imported_as_alias(self):
        files = self.valid_files()
        files["helpers.py"] = "from os import execv as replace_process\nreplace_process('/bin/sh', ['sh'])\n"
        self.assertTrue(any("небезпечних функцій запуску процесів" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_process_execution_through_aliased_os_module(self):
        files = self.valid_files()
        files["helpers.py"] = "import os as runtime\nruntime.execv('/bin/sh', ['sh'])\n"
        self.assertTrue(any("os.execv()" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_builtins_eval_imported_as_alias(self):
        files = self.valid_files()
        files["helpers.py"] = "from builtins import eval as evaluate\nevaluate('1 + 1')\n"
        self.assertTrue(any("небезпечних builtins" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_builtins_exec_through_module_alias(self):
        files = self.valid_files()
        files["helpers.py"] = "import builtins as runtime\nruntime.exec('print(1)')\n"
        self.assertTrue(any("builtins.exec()" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_indirect_os_and_builtins_module_dict_access(self):
        for source in (
            "import os\nmodule_dict = getattr(os, '__dict__')\nrun = module_dict['system']\n",
            "import builtins as runtime\nmodule_dict = runtime.getattr(runtime, '__dict__')\nevaluate = module_dict['eval']\n",
            "import operator\nimport os\nget_dict = operator.attrgetter('__dict__')\nmodule_dict = get_dict(os)\nrun = module_dict['system']\n",
            "from operator import attrgetter as fields\nimport builtins\nget_dict = fields('__dict__')\nmodule_dict = get_dict(builtins)\nevaluate = module_dict['eval']\n",
        ):
            with self.subTest(source=source):
                files = self.valid_files()
                files["helpers.py"] = source
                self.assertTrue(any(
                    "__dict__" in error
                    for error in validate_generated_project(files, require_discord=True)
                ))
    def test_does_not_flag_unrelated_attrgetter_methods(self):
        for source in (
            "custom.attrgetter('__dict__')\n",
            "attrgetter('__dict__')\n",
            "operator.attrgetter('__dict__')\n",
        ):
            with self.subTest(source=source):
                files = self.valid_files()
                files["helpers.py"] = source
                self.assertFalse(any(
                    "__dict__" in error
                    for error in validate_generated_project(files, require_discord=True)
                ))

    def test_rejects_direct_builtins_namespace_access(self):
        for source in (
            "result = __builtins__['eval']('1 + 1')\n",
            "__builtins__.exec('print(1)')\n",
            "getattr(__builtins__, 'exec')('print(1)')\n",
        ):
            with self.subTest(source=source):
                files = self.valid_files()
                files['helpers.py'] = source
                self.assertTrue(any(
                    '__builtins__' in error or 'словник os/builtins' in error or 'frame' in error
                    for error in validate_generated_project(files, require_discord=True)
                ))

    def test_rejects_builtins_namespace_via_globals_locals_and_vars(self):
        for source in (
            "eval_fn = globals()['__builtins__']['eval']\n",
            "exec_fn = locals()['__builtins__']['exec']\n",
            "compile_fn = vars()['__builtins__']['compile']\n",
            "builtins_ns = globals().get('__builtins__')\n",
            "namespace = globals()\neval_fn = namespace['__builtins__']['eval']\n",
            "namespace = locals()\nnamespace2 = namespace\nexec_fn = namespace2.get('__builtins__')['exec']\n",
            "namespace = vars()\nnamespace_copy = namespace.copy()\neval_fn = namespace_copy['__builtins__']['eval']\n",
            "g = globals\nnamespace = g()\neval_fn = namespace['__builtins__']['eval']\n",
            "local_fn = locals\nlocal_alias = local_fn\nnamespace = local_alias()\nexec_fn = namespace.get('__builtins__')['exec']\n",
            "builtins_ns = globals().__getitem__('__builtins__')\n",
            "builtins_ns = globals().pop('__builtins__')\n",
            "builtins_ns = getattr(globals(), '__builtins__')\n",
            "get = getattr\nbuiltins_ns = get(globals(), '__builtins__')\n",
            "from builtins import getattr as fetch\nbuiltins_ns = fetch(locals(), '__builtins__')\n",
            "import builtins as runtime\nbuiltins_ns = runtime.getattr(globals(), '__builtins__')\n",
            "import builtins\nfetch = builtins.getattr\nbuiltins_ns = fetch(locals(), '__builtins__')\n",
            "import operator\nbuiltins_ns = operator.getitem(globals(), '__builtins__')\n",
            "import sys\nframe = sys._getframe()\neval_fn = frame.f_builtins['eval']\n",
            "import sys\nframe = sys._getframe()\ng = frame.f_globals\n",
            "import inspect\nframe = inspect.currentframe()\nb = frame.f_builtins\n",
            "import inspect\nframe = inspect.stack()[0].frame\ng = frame.f_globals\n",
            "import sys\nget_frame = sys._getframe\nframe = get_frame()\ng = frame.f_globals\n",
            "from sys import _getframe as gf\nframe = gf()\nb = frame.f_builtins\n",
            "import inspect\ncurrent = inspect.currentframe\nframe = current()\ng = frame.f_globals\n",
            "from inspect import currentframe as cf\nframe = cf()\nb = frame.f_builtins\n",
            "import sys\nget_frame = getattr(sys, '_getframe')\nframe = get_frame()\n",
            "import sys\nframe = sys._getframe()\nget = getattr\ng = get(frame, 'f_globals')\n",
            "import sys\nframe = sys._getframe()\ng = frame.__getattribute__('f_globals')\n",
            "import sys\nframe = sys._getframe()\nfrom operator import attrgetter\ng = attrgetter('f_builtins')(frame)\n",
            "import builtins\nimport sys\nget_frame = builtins.getattr(sys, '_getframe')\nframe = get_frame()\n",
            "import builtins\nimport sys\nframe = sys._getframe()\nget = builtins.getattr\ng = get(frame, 'f_globals')\n",
            "import sys\nframe = sys._getframe()\nget_attribute = frame.__getattribute__\ng = get_attribute('f_globals')\n",
            "import os\nmodule_dict = vars(os)\nrun = module_dict['system']\n",
            "import builtins\nv = vars\nmodule_dict = v(builtins)\neval_fn = module_dict['eval']\n",
        ):
            with self.subTest(source=source):
                files = self.valid_files()
                files['helpers.py'] = source
                self.assertTrue(any(
                    '__builtins__' in error or 'словник os/builtins' in error or 'frame' in error
                    for error in validate_generated_project(files, require_discord=True)
                ))

    def test_rejects_importlib_dynamic_module_loading(self):
        for source in (
            "import importlib\nimportlib.import_module('subprocess')\n",
            "from importlib import import_module as load\nload('subprocess')\n",
        ):
            with self.subTest(source=source):
                files = self.valid_files()
                files["helpers.py"] = source
                self.assertTrue(any("importlib" in error or "import_module" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_dangerous_os_and_builtins_access_through_module_dict(self):
        cases = [
            "import os\nos.__dict__['system']('echo unsafe')\n",
            "import os as runtime\nfunctions = runtime.__dict__\nfunctions['popen']('echo unsafe')\n",
            "import builtins\nbuiltins.__dict__['exec']('print(1)')\n",
            "import builtins as core\nnamespace = core.__dict__\nnamespace['eval']('1 + 1')\n",
        ]
        for source in cases:
            with self.subTest(source=source):
                files = self.valid_files()
                files["helpers.py"] = source
                self.assertTrue(
                    any("__dict__" in error for error in validate_generated_project(files, require_discord=True))
                )

    def test_rejects_dangerous_os_and_builtins_access_through_getattr(self):
        for source in (
            "import os as runtime\ngetattr(runtime, 'system')('echo unsafe')\n",
            "import builtins as runtime\ngetattr(runtime, 'exec')('print(1)')\n",
            "import os as runtime\ngetattr(runtime, 'sys' + 'tem')('echo unsafe')\n",
            "import builtins as runtime\nname = 'ex' + 'ec'\ngetattr(runtime, name)('print(1)')\n",
            "import os as runtime\nget = getattr\nget(runtime, 'system')('echo unsafe')\n",
            "import builtins as runtime\nget = getattr\nget(runtime, 'exec')('print(1)')\n",
        ):
            with self.subTest(source=source):
                files = self.valid_files()
                files["helpers.py"] = source
                self.assertTrue(any("getattr" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_frame_introspection_with_constant_string_concatenation(self):
        for source in (
            'import sys\nget_frame = getattr(sys, "_get" + "frame")\nframe = get_frame()\n',
            'import sys\nframe = sys._getframe()\nget = getattr\ng = get(frame, "f_" + "globals")\n',
            'import sys\nfrom operator import attrgetter\nframe = sys._getframe()\nread = attrgetter("f_" + "builtins")\nb = read(frame)\n',
            'import sys\nframe = sys._getframe()\nread = frame.__getattribute__\ng = read("f_" + "globals")\n',
        ):
            with self.subTest(source=source):
                files = self.valid_files()
                files["helpers.py"] = source
                self.assertTrue(any(
                    "frame" in error
                    for error in validate_generated_project(files, require_discord=True)
                ))

    def test_rejects_syntax_error_in_helper_module(self):
        files = self.valid_files()
        files["helpers.py"] = "def broken(:\n"
        self.assertTrue(any("helpers.py" in error and "Синтаксична помилка" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_missing_common_import_dependency(self):
        files = self.valid_files()
        files["main.py"] += "\nimport requests\n"
        files["requirements.txt"] = "discord.py\n"
        self.assertTrue(any("requests" in error and "requirements.txt" in error for error in validate_generated_project(files, require_discord=True)))

    def test_accepts_version_pinned_dependencies(self):
        files = self.valid_files()
        files["requirements.txt"] = "discord.py==2.7.1\naiohttp==3.14.5\n"
        self.assertEqual(validate_generated_project(files, require_discord=True), [])


    def test_rejects_discord_py_below_supported_minimum(self):
        files = self.valid_files()
        files["requirements.txt"] = "discord.py>=2.7.0\naiohttp==3.14.5\n"
        self.assertTrue(any("не нижче 2.7.1" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_aiohttp_below_supported_minimum(self):
        files = self.valid_files()
        files["requirements.txt"] = "discord.py==2.7.1\naiohttp>=3.14.4\n"
        self.assertTrue(any("aiohttp не нижче 3.14.5" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_unpinned_discord_runtime_dependencies(self):
        files = self.valid_files()
        files["requirements.txt"] = "discord.py\naiohttp\n"
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("не нижче 2.7.1" in error for error in errors))
        self.assertTrue(any("aiohttp не нижче 3.14.5" in error for error in errors))

    def test_rejects_secret_access_through_environ_get_in_helper(self):
        files = self.valid_files()
        files["helpers.py"] = 'import os\nkey = os.environ.get("GITHUB_TOKEN")\n'
        self.assertTrue(any("GITHUB_TOKEN" in error and "helpers.py" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_hardcoded_groq_key_pattern(self):
        files = self.valid_files()
        files["helpers.py"] = 'API_KEY = "gsk_ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890"\n'
        self.assertTrue(any("секрет" in error and "helpers.py" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_hardcoded_secret_in_env_file(self):
        files = self.valid_files()
        files[".env"] = "GROQ_API_KEY=gsk_ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890"
        self.assertTrue(any("секрет" in error and ".env" in error for error in validate_generated_project(files, require_discord=True)))


    def test_rejects_gateway_start_with_a_different_token(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            'await bot.start(os.getenv("DISCORD_TOKEN"))',
            'token = os.getenv("DISCORD_TOKEN")' + chr(10) + '    await bot.start("another-token")',
        )
        self.assertTrue(any("саме з DISCORD_TOKEN" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_unregistered_ready_callback(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "@bot.event\nasync def on_ready():",
            "async def on_ready():",
        )
        self.assertTrue(any("on_ready()" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_unrelated_root_route_when_health_payload_is_elsewhere(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            'app.router.add_get("/", health_handler)',
            'app.router.add_get("/", other_handler)\n\ndef other_handler(request):\n    return {"status": "ok"}',
        )
        self.assertTrue(any("кореневого маршруту" in error for error in validate_generated_project(files, require_discord=True)))

    
    def test_rejects_global_only_slash_command_sync(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "bot.tree.copy_global_to(guild=guild)",
            "pass",
        ).replace(
            "synced = await bot.tree.sync(guild=guild)",
            "synced = await bot.tree.sync()",
        )
        self.assertTrue(any("sync(guild=guild)" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_global_sync_even_when_guild_sync_is_present(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "    discord_ready = True",
            "    await bot.tree.sync()" + chr(10) + "    discord_ready = True",
        )
        self.assertTrue(any("Заборонено глобальний" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_guild_sync_that_returns_no_commands(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            '    if not synced:\n'
            '        raise RuntimeError("No slash commands were synchronized")\n',
            '',
        )
        self.assertTrue(any(
            "відхиляти порожній результат" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_empty_sync_guard_after_count_return(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            '    if not synced:\n'
            '        raise RuntimeError("No slash commands were synchronized")\n'
            '    return len(synced)\n',
            '    return len(synced)\n'
            '    if not synced:\n'
            '        raise RuntimeError("No slash commands were synchronized")\n',
        )
        self.assertTrue(any(
            "відхиляти порожній результат" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_missing_exact_registered_command_metadata_check(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            '    expected_names = {command.name for command in bot.tree.get_commands(guild=guild)}\n'
            '    synced_names = {command.name for command in synced}\n'
            '    if expected_names != synced_names:\n'
            '        raise RuntimeError("Discord slash command registration mismatch")\n',
            '',
        )
        self.assertTrue(any(
            "порівнювати назви локальних" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_inverted_registered_command_metadata_comparison(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "if expected_names != synced_names:",
            "if expected_names == synced_names:",
        )
        self.assertTrue(any(
            "порівнювати назви локальних" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_global_command_metadata_lookup(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "bot.tree.get_commands(guild=guild)",
            "bot.tree.get_commands()",
        )
        self.assertTrue(any(
            "порівнювати назви локальних" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_empty_sync_guard_with_early_return_before_raise(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            '    if not synced:\n'
            '        raise RuntimeError("No slash commands were synchronized")\n'
            '    return len(synced)\n',
            '    if not synced:\n'
            '        return len(synced)\n'
            '        raise RuntimeError("No slash commands were synchronized")\n'
            '    return len(synced)\n',
        )
        self.assertTrue(any(
            "відхиляти порожній результат" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_unawaited_or_swallowed_guild_sync_task(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "        await sync_guild_commands(guild)",
            "        await asyncio.gather(sync_guild_commands(guild), return_exceptions=True)",
        )
        self.assertTrue(any(
            "on_ready() має синхронізувати slash-команди" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_swallowed_guild_sync_failure(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "    for guild in bot.guilds:\n"
            "        await sync_guild_commands(guild)\n",
            "    for guild in bot.guilds:\n"
            "        try:\n"
            "            await sync_guild_commands(guild)\n"
            "        except RuntimeError:\n"
            "            pass\n",
        )
        self.assertTrue(any(
            "не має придушувати помилки sync_guild_commands" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_swallowed_guild_join_sync_failure(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "@bot.event\nasync def on_guild_join(guild):\n"
            "    await sync_guild_commands(guild)\n",
            "@bot.event\nasync def on_guild_join(guild):\n"
            "    try:\n"
            "        await sync_guild_commands(guild)\n"
            "    except RuntimeError:\n"
            "        pass\n",
        )
        self.assertTrue(any(
            "on_guild_join() не має придушувати помилки" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_allows_guild_sync_error_to_propagate(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "    for guild in bot.guilds:\n"
            "        await sync_guild_commands(guild)\n",
            "    for guild in bot.guilds:\n"
            "        try:\n"
            "            await sync_guild_commands(guild)\n"
            "        except RuntimeError:\n"
            "            raise\n",
        )
        self.assertEqual(validate_generated_project(files, require_discord=True), [])

    def test_rejects_missing_guild_join_sync(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "@bot.event\nasync def on_guild_join(guild):\n    await sync_guild_commands(guild)\n",
            "",
        )
        self.assertTrue(any("on_guild_join()" in error for error in validate_generated_project(files, require_discord=True)))

    
    def test_rejects_health_handler_without_json_response(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "return web.json_response(",
            "return dict(",
        )
        self.assertTrue(any("web.json_response" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_ready_flag_before_guild_command_sync(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "    for guild in bot.guilds:" + chr(10)
            + "        await sync_guild_commands(guild)" + chr(10)
            + "    commands_synced = True" + chr(10)
            + "    discord_ready = True",
            "    discord_ready = True" + chr(10)
            + "    for guild in bot.guilds:" + chr(10)
            + "        await sync_guild_commands(guild)" + chr(10)
            + "    commands_synced = True",
        )
        self.assertIn("    discord_ready = True" + chr(10) + "    for guild in bot.guilds", files["main.py"])
        self.assertTrue(any(
            "on_ready()" in error or "commands_synced" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    
    def test_rejects_stringified_bot_identity(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "bot.user.id if bot.user else None",
            "str(bot.user.id) if bot.user else None",
        )
        self.assertTrue(any("JSON integer" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_kick_without_role_and_self_protection(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def kick(interaction, member, guild, bot_member):\n"
            "    await member.kick()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("Команда /kick не має повного захисту" in error for error in errors))

    def test_rejects_clear_without_old_message_specific_fallback(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def clear(interaction, count):\n"
            "    if count < 1 or count > 100: return\n"
            "    if not interaction.user.guild_permissions.manage_messages: return\n"
            "    await interaction.channel.purge(limit=count, bulk=True)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("50034" in error for error in errors))

    def test_rejects_unban_without_checking_existing_ban(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def unban(interaction, user):\n"
            "    await interaction.guild.unban(user)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/unban" in error and "fetch_ban" in error for error in errors))


    def execute_async_handler(self, source, handler_name, namespace):
        tree = ast.parse(source)
        handler = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == handler_name
        )
        isolated = ast.Module(body=[handler], type_ignores=[])
        exec(compile(isolated, "<generated-handler>", "exec"), namespace)
        return namespace[handler_name]

    def test_kick_handler_runtime_blocks_actor_without_permission(self):
        source = """
async def kick(interaction, member, guild, bot_member):
    if not interaction.user.guild_permissions.kick_members: return
    if not bot_member.guild_permissions.kick_members: return
    if member.top_role >= bot_member.top_role: return
    if interaction.user.id != guild.owner_id and member.top_role >= interaction.user.top_role: return
    if member.id in (interaction.user.id, guild.owner_id, bot.user.id): return
    await member.kick()
"""
        files = self.valid_files()
        files["main.py"] += source
        errors = validate_generated_project(files, require_discord=True)
        self.assertFalse(any("Команда /kick не має повного захисту" in error for error in errors))
        member = SimpleNamespace(id=20, top_role=1, kick=AsyncMock())
        interaction = SimpleNamespace(
            user=SimpleNamespace(
                id=10, top_role=3,
                guild_permissions=SimpleNamespace(kick_members=False),
            )
        )
        bot_member = SimpleNamespace(
            top_role=2, guild_permissions=SimpleNamespace(kick_members=True)
        )
        handler = self.execute_async_handler(
            source, "kick", {"bot": SimpleNamespace(user=SimpleNamespace(id=999))}
        )
        asyncio.run(handler(interaction, member, SimpleNamespace(owner_id=1), bot_member))
        member.kick.assert_not_awaited()

    def test_kick_handler_runtime_allows_authorized_target(self):
        source = """
async def kick(interaction, member, guild, bot_member):
    if not interaction.user.guild_permissions.kick_members: return
    if not bot_member.guild_permissions.kick_members: return
    if member.top_role >= bot_member.top_role: return
    if interaction.user.id != guild.owner_id and member.top_role >= interaction.user.top_role: return
    if member.id in (interaction.user.id, guild.owner_id, bot.user.id): return
    await member.kick()
"""
        member = SimpleNamespace(id=20, top_role=1, kick=AsyncMock())
        interaction = SimpleNamespace(
            user=SimpleNamespace(
                id=10, top_role=3,
                guild_permissions=SimpleNamespace(kick_members=True),
            )
        )
        bot_member = SimpleNamespace(
            top_role=2, guild_permissions=SimpleNamespace(kick_members=True)
        )
        handler = self.execute_async_handler(
            source, "kick", {"bot": SimpleNamespace(user=SimpleNamespace(id=999))}
        )
        asyncio.run(handler(interaction, member, SimpleNamespace(owner_id=1), bot_member))
        member.kick.assert_awaited_once()

    def test_kick_handler_runtime_blocks_bot_hierarchy_and_protected_targets(self):
        source = """
async def kick(interaction, member, guild, bot_member):
    if not interaction.user.guild_permissions.kick_members: return
    if not bot_member.guild_permissions.kick_members: return
    if member.top_role >= bot_member.top_role: return
    if interaction.user.id != guild.owner_id and member.top_role >= interaction.user.top_role: return
    if member.id in (interaction.user.id, guild.owner_id, bot.user.id): return
    await member.kick()
"""
        scenarios = (
            {"bot_permission": False, "member_role": 1, "bot_role": 2, "actor_role": 3, "member_id": 20},
            {"bot_permission": True, "member_role": 2, "bot_role": 2, "actor_role": 3, "member_id": 20},
            {"bot_permission": True, "member_role": 2, "bot_role": 3, "actor_role": 1, "member_id": 20},
            {"bot_permission": True, "member_role": 1, "bot_role": 2, "actor_role": 3, "member_id": 10},
            {"bot_permission": True, "member_role": 1, "bot_role": 2, "actor_role": 3, "member_id": 1},
            {"bot_permission": True, "member_role": 1, "bot_role": 2, "actor_role": 3, "member_id": 999},
        )
        for case in scenarios:
            with self.subTest(case=case):
                member = SimpleNamespace(
                    id=case["member_id"],
                    top_role=case["member_role"],
                    kick=AsyncMock(),
                )
                interaction = SimpleNamespace(
                    user=SimpleNamespace(
                        id=10,
                        top_role=case["actor_role"],
                        guild_permissions=SimpleNamespace(kick_members=True),
                    )
                )
                bot_member = SimpleNamespace(
                    top_role=case["bot_role"],
                    guild_permissions=SimpleNamespace(kick_members=case["bot_permission"]),
                )
                handler = self.execute_async_handler(
                    source, "kick", {"bot": SimpleNamespace(user=SimpleNamespace(id=999))}
                )
                asyncio.run(handler(interaction, member, SimpleNamespace(owner_id=1), bot_member))
                member.kick.assert_not_awaited()

    def test_clear_handler_runtime_blocks_invalid_count_and_missing_permission(self):
        source = """
async def clear(interaction, count):
    if count < 1 or count > 100: return
    if not interaction.user.guild_permissions.manage_messages: return
    await interaction.channel.purge(limit=count)
"""
        files = self.valid_files()
        files["main.py"] += source
        errors = validate_generated_project(files, require_discord=True)
        self.assertFalse(any("/clear" in error for error in errors))
        handler = self.execute_async_handler(source, "clear", {})
        purge = AsyncMock()
        interaction = SimpleNamespace(
            user=SimpleNamespace(
                guild_permissions=SimpleNamespace(manage_messages=True)
            ),
            channel=SimpleNamespace(purge=purge),
        )
        asyncio.run(handler(interaction, 101))
        purge.assert_not_awaited()
        interaction.user.guild_permissions.manage_messages = False
        asyncio.run(handler(interaction, 10))
        purge.assert_not_awaited()
        interaction.user.guild_permissions.manage_messages = True
        asyncio.run(handler(interaction, 10))
        purge.assert_awaited_once_with(limit=10)

    def test_rejects_clear_guards_that_only_contain_tokens(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def clear(interaction, count):\n"
            "    if count < 1 or count > 100: print('bad count')\n"
            "    if not interaction.user.guild_permissions.manage_messages: print('denied')\n"
            "    await interaction.channel.purge(limit=count)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/clear" in error and "блокувати кількість" in error for error in errors))

    def test_rejects_clear_permission_check_hidden_in_nested_branch(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def clear(interaction, count):\n"
            "    if count < 1 or count > 100: return\n"
            "    if interaction.guild:\n"
            "        if not interaction.user.guild_permissions.manage_messages: return\n"
            "    await interaction.channel.purge(limit=count)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/clear" in error and "блокувати кількість" in error for error in errors))

    def test_rejects_clear_count_bounds_combined_with_and(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def clear(interaction, count):\n"
            "    if count < 1 and count > 100: return\n"
            "    if not interaction.user.guild_permissions.manage_messages: return\n"
            "    await interaction.channel.purge(limit=count)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/clear" in error and "блокувати кількість" in error for error in errors))

    def test_rejects_clear_permission_check_with_compound_negation(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def clear(interaction, count):\n"
            "    if count < 1 or count > 100: return\n"
            "    if not (interaction.user.guild_permissions.manage_messages and interaction.guild): return\n"
            "    await interaction.channel.purge(limit=count)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/clear" in error and "блокувати кількість" in error for error in errors))

    def test_rejects_clear_guards_after_purge(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def clear(interaction, count):\n"
            "    await interaction.channel.purge(limit=count)\n"
            "    if count < 1 or count > 100: return\n"
            "    if not interaction.user.guild_permissions.manage_messages: return\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/clear" in error and "блокувати кількість" in error for error in errors))

    def test_rejects_purge_before_guards_even_when_later_purge_is_guarded(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def clear(interaction, count, should_purge):\n"
            "    if should_purge:\n"
            "        await interaction.channel.purge(limit=1)\n"
            "    if count < 1 or count > 100: return\n"
            "    if not interaction.user.guild_permissions.manage_messages: return\n"
            "    await interaction.channel.purge(limit=count)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/clear" in error and "блокувати кількість" in error for error in errors))

    def test_accepts_clear_with_exiting_bounds_and_permission_guards(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def clear(interaction, count):\n"
            "    if count < 1 or count > 100: return\n"
            "    if not interaction.user.guild_permissions.manage_messages: return\n"
            "    await interaction.channel.purge(limit=count)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertFalse(any("/clear" in error and "блокувати кількість" in error for error in errors))

    def test_rejects_unban_check_after_unban_action(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def unban(interaction, user):\n"
            "    await interaction.guild.unban(user)\n"
            "    await interaction.guild.fetch_ban(user)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/unban" in error and "перед кожною" in error for error in errors))

    def test_rejects_helper_used_only_by_unreachable_wrapper(self):
        files = self.valid_files()
        files["main.py"] += (
            "\ndef fake_helper():\n"
            "    return True\n"
            "def unused_wrapper():\n"
            "    return fake_helper()\n"
            "def test_fake_helper():\n"
            "    assert fake_helper()\n"
            "def run_self_tests():\n"
            "    test_normalize_count()\n"
            "    test_fake_helper()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("використовується робочою логікою" in error for error in errors))

    def test_rejects_self_test_helper_not_used_by_bot_logic(self):
        files = self.valid_files()
        files["main.py"] += (
            "\ndef fake_helper():\n"
            "    return True\n"
            "def test_fake_helper():\n"
            "    assert fake_helper()\n"
            "def run_self_tests():\n"
            "    test_normalize_count()\n"
            "    test_fake_helper()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("використовується робочою логікою" in error for error in errors))

    def test_rejects_unban_lookup_for_different_user(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def unban(interaction, user, other_user):\n"
            "    await interaction.guild.fetch_ban(other_user)\n"
            "    await interaction.guild.unban(user)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/unban" in error and "того самого користувача" in error for error in errors))

    def test_rejects_unban_lookup_on_different_guild(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def unban(interaction, user, other_guild):\n"
            "    await other_guild.fetch_ban(user)\n"
            "    await interaction.guild.unban(user)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/unban" in error and "перед кожною" in error for error in errors))

    def test_accepts_unban_lookup_before_action(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def unban(interaction, user):\n"
            "    await interaction.guild.fetch_ban(user)\n"
            "    await interaction.guild.unban(user)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertFalse(any("/unban" in error for error in errors))

    def test_rejects_unban_target_rebound_after_lookup(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def unban(interaction, user_id, replacement_id):\n"
            "    await interaction.guild.fetch_ban(user_id)\n"
            "    user_id = replacement_id\n"
            "    await interaction.guild.unban(user_id)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/unban" in error and "того самого користувача" in error for error in errors))

    def test_rejects_unban_lookup_hidden_in_unreachable_branch(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def unban(interaction, user):\n"
            "    if False:\n"
            "        await interaction.guild.fetch_ban(user)\n"
            "    await interaction.guild.unban(user)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/unban" in error and "тому самому блоці" in error for error in errors), repr(errors))

    def test_accepts_unban_lookup_and_action_in_same_try_block(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def unban(interaction, user):\n"
            "    try:\n"
            "        await interaction.guild.fetch_ban(user)\n"
            "        await interaction.guild.unban(user)\n"
            "    except Exception:\n"
            "        return\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertFalse(any("/unban" in error for error in errors))

    def test_rejects_chat_history_without_async_lock(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nCHAT_HISTORY = {}\n"
            "async def generate_chat_reply(message): return 'ok'\n"
            "async def on_message(message):\n"
            "    await generate_chat_reply(message)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("asyncio.Lock" in error for error in errors))

    def test_accepts_chat_history_with_lock(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nCHAT_HISTORY = {}\n"
            "CHAT_LOCKS = [asyncio.Lock() for _ in range(8)]\n"
            "async def generate_chat_reply(message): return 'ok'\n"
            "async def on_message(message):\n"
            "    lock = CHAT_LOCKS[0]\n"
            "    async with lock:\n"
            "        await generate_chat_reply(message)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertFalse(any("asyncio.Lock" in error for error in errors))


    def test_rejects_ban_without_separate_bot_permission_check(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def ban(interaction, member, guild, bot_member):\n"
            "    if not interaction.user.guild_permissions.ban_members: return\n"
            "    if member.top_role >= bot_member.top_role: return\n"
            "    if interaction.user.id != guild.owner_id and member.top_role >= interaction.user.top_role: return\n"
            "    if member.id in (interaction.user.id, guild.owner_id, bot.user.id): return\n"
            "    await member.ban()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("bot permission" in error for error in errors if "Команда /ban не має повного захисту" in error))

    def test_accepts_ban_with_all_exit_guards(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def ban(interaction, member, guild, bot_member):\n"
            "    if not interaction.user.guild_permissions.ban_members: return\n"
            "    if not bot_member.guild_permissions.ban_members: return\n"
            "    if member.top_role >= bot_member.top_role: return\n"
            "    if interaction.user.id != guild.owner_id and member.top_role >= interaction.user.top_role: return\n"
            "    if member.id in (interaction.user.id, guild.owner_id, bot.user.id): return\n"
            "    await member.ban()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertFalse(any("Команда /ban не має повного захисту" in error for error in errors))

    def test_rejects_kick_without_separate_bot_permission_check(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def kick(interaction, member, guild, bot_member):\n"
            "    if not interaction.user.guild_permissions.kick_members: return\n"
            "    if member.top_role >= bot_member.top_role: return\n"
            "    if interaction.user.id != guild.owner_id and member.top_role >= interaction.user.top_role: return\n"
            "    await member.kick()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("bot permission" in error for error in errors))

    def test_rejects_moderation_guard_tokens_that_do_not_block_action(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def kick(interaction, member, guild, bot_member):\n"
            "    if not interaction.user.guild_permissions.kick_members: print('denied')\n"
            "    if not bot_member.guild_permissions.kick_members: print('denied')\n"
            "    if member.top_role >= bot_member.top_role: print('denied')\n"
            "    if interaction.user.id != guild.owner_id and member.top_role >= interaction.user.top_role: print('denied')\n"
            "    if member.id in (interaction.user.id, guild.owner_id, bot.user.id): print('denied')\n"
            "    await member.kick()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /kick не має повного захисту" in error
            and "actor permission" in error
            and "bot permission" in error
            and "bot role hierarchy" in error
            and "actor role hierarchy" in error
            and "self/owner/bot protection" in error
            for error in errors
        ))

    def test_accepts_moderation_guards_that_exit_before_action(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def kick(interaction, member, guild, bot_member):\n"
            "    if not interaction.user.guild_permissions.kick_members: return\n"
            "    if not bot_member.guild_permissions.kick_members: return\n"
            "    if member.top_role >= bot_member.top_role: return\n"
            "    if interaction.user.id != guild.owner_id and member.top_role >= interaction.user.top_role: return\n"
            "    if member.id in (interaction.user.id, guild.owner_id, bot.user.id): return\n"
            "    await member.kick()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertFalse(any("Команда /kick не має повного захисту" in error for error in errors))

    def test_rejects_unrelated_identity_tokens_in_protection_guard(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def kick(interaction, member, guild, bot_member):\n"
            "    if not interaction.user.guild_permissions.kick_members: return\n"
            "    if not bot_member.guild_permissions.kick_members: return\n"
            "    if member.top_role >= bot_member.top_role: return\n"
            "    if interaction.user.id != guild.owner_id and member.top_role >= interaction.user.top_role: return\n"
            "    if member.id in (1, 2, 3) or interaction.user.id == -1 or guild.owner_id == -1 or bot.user.id == -1: return\n"
            "    await member.kick()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "self/owner/bot protection" in error
            for error in errors if "Команда /kick не має повного захисту" in error
        ))

    def test_rejects_nested_conditional_return_as_permission_guard(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def kick(interaction, member, guild, bot_member):\n"
            "    if not interaction.user.guild_permissions.kick_members:\n"
            "        if interaction.user.id == -1: return\n"
            "    if not bot_member.guild_permissions.kick_members: return\n"
            "    if member.top_role >= bot_member.top_role: return\n"
            "    if interaction.user.id != guild.owner_id and member.top_role >= interaction.user.top_role: return\n"
            "    if member.id in (interaction.user.id, guild.owner_id, bot.user.id): return\n"
            "    await member.kick()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "actor permission" in error
            for error in errors if "Команда /kick не має повного захисту" in error
        ))

    def test_rejects_guards_nested_under_unrelated_conditions(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def kick(interaction, member, guild, bot_member):\n"
            "    if bot.is_ready():\n"
            "        if not interaction.user.guild_permissions.kick_members: return\n"
            "    if not bot_member.guild_permissions.kick_members: return\n"
            "    if member.top_role >= bot_member.top_role: return\n"
            "    if interaction.user.id != guild.owner_id and member.top_role >= interaction.user.top_role: return\n"
            "    if member.id in (interaction.user.id, guild.owner_id, bot.user.id): return\n"
            "    await member.kick()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "actor permission" in error
            for error in errors if "Команда /kick не має повного захисту" in error
        ))

    
    def test_rejects_hardcoded_stripe_secret_and_webhook_keys(self):
        for name, value in (
            ("stripe_secret", "sk_live_" + "A" * 32),
            ("stripe_test_secret", "sk_test_" + "B" * 32),
            ("stripe_restricted", "rk_test_" + "C" * 32),
            ("stripe_webhook", "whsec_" + "D" * 32),
        ):
            with self.subTest(name=name):
                files = self.valid_files()
                files["helpers.py"] = f'{name.upper()} = "{value}"\n'
                self.assertTrue(any(
                    "секрет" in error and "helpers.py" in error
                    for error in validate_generated_project(files, require_discord=True)
                ))

    def test_rejects_hardcoded_google_api_key_pattern(self):
        files = self.valid_files()
        files["helpers.py"] = 'GOOGLE_API_KEY = "AIzaSyDUMMY0123456789abcdefghijkLMNOPQrstuv"\n'
        self.assertTrue(any("секрет" in error and "helpers.py" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_hardcoded_huggingface_token_pattern(self):
        files = self.valid_files()
        files["helpers.py"] = 'HF_TOKEN = "hf_ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"\n'
        self.assertTrue(any("секрет" in error and "helpers.py" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_wildcard_imports_from_sensitive_modules(self):
        for source in (
            "from os import *\nresult = system('echo unsafe')\n",
            "from builtins import *\nexec('print(1)')\n",
            "from importlib import *\nload_module('subprocess')\n",
            "from subprocess import *\n",
            "from pickle import *\n",
        ):
            with self.subTest(source=source):
                files = self.valid_files()
                files["helpers.py"] = source
                self.assertTrue(any(
                    "wildcard-імпорт" in error
                    for error in validate_generated_project(files, require_discord=True)
                ))

    def test_rejects_aliased_dangerous_callables(self):
        cases = (
            "import os\nrun = os.system\nrun('echo unsafe')\n",
            "import os as runtime\nfirst = runtime.popen\nsecond = first\nsecond('echo unsafe')\n",
            "import builtins as core\nexecute = core.exec\nexecute('print(1)')\n",
            "run = eval\nrun('1 + 1')\n",
            "first = __import__\nsecond = first\nmodule = second('os')\nmodule.system('echo unsafe')\n",
            "run = compile\nrun('print(1)', '<x>', 'exec')\n",
            "run, = (eval,)\nrun('1 + 1')\n",
            "first, second = (__import__, None)\nmodule = first('os')\nmodule.system('echo unsafe')\n",
            "first, second = (None, __import__)\nmodule = second('os')\nmodule.system('echo unsafe')\n",
        )
        for source in cases:
            with self.subTest(source=source):
                files = self.valid_files()
                files["helpers.py"] = source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any("імпортованої функції запуску процесів" in e or "імпортованої функції виконання коду" in e for e in errors))

    def test_moderation_validation_traces_helper_call_chains(self):
        cases = (
            (
                "async def perform_ban(member):\n"
                "    await member.ban()\n"
                "@bot.tree.command(name=\"ban\")\n"
                "async def ban(interaction, member):\n"
                "    await perform_ban(member)\n"
            ),
            (
                "async def low_level_ban(member):\n"
                "    await member.ban()\n"
                "async def perform_ban(member):\n"
                "    await low_level_ban(member)\n"
                "@bot.tree.command(name=\"ban\")\n"
                "async def ban(interaction, member):\n"
                "    await perform_ban(member)\n"
            ),
            (
                "async def perform_ban(member):\n"
                "    await member.ban()\n"
                "    await perform_ban(member)\n"
                "@bot.tree.command(name=\"ban\")\n"
                "async def ban(interaction, member):\n"
                "    await perform_ban(member)\n"
            ),
            (
                "async def first_helper(member):\n"
                "    await second_helper(member)\n"
                "async def second_helper(member):\n"
                "    await first_helper(member)\n"
                "    await member.ban()\n"
                "@bot.tree.command(name=\"ban\")\n"
                "async def ban(interaction, member):\n"
                "    await first_helper(member)\n"
            ),
            (
                "@bot.tree.command(name=\"ban\")\n"
                "async def ban(interaction, member):\n"
                "    async def perform_ban(target):\n"
                "        await target.ban()\n"
                "    await perform_ban(member)\n"
            ),
            (
                "async def perform_ban(member):\n"
                "    async def nested_ban(target):\n"
                "        await target.ban()\n"
                "    await nested_ban(member)\n"
                "@bot.tree.command(name=\"ban\")\n"
                "async def ban(interaction, member):\n"
                "    await perform_ban(member)\n"
            ),
        )
        for source in cases:
            with self.subTest(source=source):
                files = self.valid_files()
                files["main.py"] = files["main.py"] + chr(10) + source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /ban не має повного захисту" in error
                    for error in errors
                ), errors)

    def test_moderation_validation_traces_local_action_aliases(self):
        cases = (
            "    action = member.ban\n"
            "    await action()\n",
            "    action = getattr(member, \"ban\")\n"
            "    await action()\n",
            "    action = member.ban\n"
            "    next_action = action\n"
            "    await next_action()\n",
        )
        for body in cases:
            with self.subTest(body=body):
                files = self.valid_files()
                files["main.py"] += (
                    "\n@bot.tree.command(name=\"ban\")\n"
                    "async def ban(interaction, member):\n"
                    + body
                )
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /ban не має повного захисту" in error
                    for error in errors
                ), errors)

    def test_moderation_validation_fails_closed_on_dynamic_member_getattr(self):
        cases = (
            "    await getattr(member, method_name)()\n",
            "    action = getattr(member, method_name)\n"
            "    await action()\n",
            "    resolve = getattr\n"
            "    await resolve(member, method_name)()\n",
            "    target = member\n"
            "    await getattr(target, method_name)()\n",
            "    victim = member\n"
            "    await getattr(victim, method_name)()\n",
            "    await getattr(user, method_name)()\n",
            "    async def invoke(victim, method_name):\n"
            "        action = getattr(victim, method_name)\n"
            "        await action()\n"
            "    await invoke(member, method_name)\n",
            "    async def invoke(victim, method_name):\n"
            "        action = getattr(victim, method_name)\n"
            "        callback = action\n"
            "        await callback()\n"
            "    await invoke(member, method_name)\n",
            "    async def invoke(victim, method_name):\n"
            "        action = getattr(victim, method_name)\n"
            "        async def inner(callback):\n"
            "            await callback()\n"
            "        await inner(action)\n"
            "    await invoke(member, method_name)\n",
            "    async def forward(victim, method_name):\n"
            "        async def inner(target, method_name):\n"
            "            action = getattr(target, method_name)\n"
            "            await action()\n"
            "        await inner(victim, method_name)\n"
            "    await forward(member, method_name)\n",
        )
        for body in cases:
            with self.subTest(body=body):
                files = self.valid_files()
                files["main.py"] += (
                    "\n@bot.tree.command(name='ban')\n"
                    "async def ban(interaction, member, user, method_name):\n"
                    + body
                )
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /ban не має повного захисту" in error
                    for error in errors
                ), errors)

    def test_moderation_validation_traces_operator_dispatch_inside_helpers(self):
        cases = (
            "import operator\n"
            "async def perform(member):\n"
            "    action = operator.methodcaller('ban')\n"
            "    await action(member)\n"
            "@bot.tree.command(name='ban')\n"
            "async def ban(interaction, member):\n"
            "    await perform(member)\n",
            "import operator as op\n"
            "async def perform(member):\n"
            "    resolve = op.attrgetter('ban')\n"
            "    await resolve(member)()\n"
            "@bot.tree.command(name='ban')\n"
            "async def ban(interaction, member):\n"
            "    await perform(member)\n",
            "from operator import methodcaller as dispatch\n"
            "async def perform(member):\n"
            "    action = dispatch('ban')\n"
            "    await action(member)\n"
            "@bot.tree.command(name='ban')\n"
            "async def ban(interaction, member):\n"
            "    await perform(member)\n",
        )
        for source in cases:
            with self.subTest(source=source):
                files = self.valid_files()
                files["main.py"] += "\n" + source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /ban не має повного захисту" in error
                    for error in errors
                ), errors)

    def test_kick_validation_traces_operator_dispatch_inside_helpers(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nimport operator as op\n"
            "async def perform(target):\n"
            "    dispatch = op.methodcaller('kick')\n"
            "    await dispatch(target)\n"
            "@bot.tree.command(name='kick')\n"
            "async def kick(interaction, member):\n"
            "    await perform(member)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /kick не має повного захисту" in error
            for error in errors
        ), errors)

    def test_moderation_validation_traces_operator_action_dispatch(self):
        cases = (
            "    await operator.methodcaller('ban')(member)\n",
            "    await operator.attrgetter('ban')(member)()\n",
            "    import operator as op\n"
            "    await op.methodcaller('ban')(member)\n",
            "    import operator as op\n"
            "    await op.attrgetter('ban')(member)()\n",
            "    from operator import methodcaller as dispatch\n"
            "    await dispatch('ban')(member)\n",
            "    from operator import attrgetter as resolve\n"
            "    await resolve('ban')(member)()\n",
        )
        for body in cases:
            with self.subTest(body=body):
                files = self.valid_files()
                files["main.py"] += (
                    "\nimport operator\n"
                    "@bot.tree.command(name='ban')\n"
                    "async def ban(interaction, member):\n"
                    + body
                )
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /ban не має повного захисту" in error
                    for error in errors
                ), errors)

    def test_moderation_validation_traces_builtins_getattr_action_aliases(self):
        cases = (
            "    action = builtins.getattr(member, 'ban')\n"
            "    await action()\n",
            "    from builtins import getattr as resolve\n"
            "    action = resolve(member, 'ban')\n"
            "    await action()\n",
            "    get = builtins.getattr\n"
            "    action = get(member, 'ban')\n"
            "    await action()\n",
        )
        for body in cases:
            with self.subTest(body=body):
                files = self.valid_files()
                files["main.py"] += (
                    "\nimport builtins\n"
                    "@bot.tree.command(name='ban')\n"
                    "async def ban(interaction, member):\n"
                    + body
                )
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /ban не має повного захисту" in error
                    for error in errors
                ), errors)

    def test_moderation_validation_fails_closed_when_action_callable_is_passed_to_helper(self):
        cases = (
            """async def invoke(callback):
    await callback()
@bot.tree.command(name="ban")
async def ban(interaction, member):
    await invoke(member.ban)
""",
            """import functools
async def invoke(callback):
    await callback()
@bot.tree.command(name="ban")
async def ban(interaction, member):
    await invoke(functools.partial(member.ban))
""",
            """async def invoke(callback):
    await callback()
@bot.tree.command(name="ban")
async def ban(interaction, member):
    await invoke(getattr(member, "ban"))
""",
        )
        for source in cases:
            with self.subTest(source=source):
                files = self.valid_files()
                files["main.py"] = files["main.py"].rstrip().removesuffix(chr(92)) + chr(10) + source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /ban не має повного захисту" in error
                    for error in errors
                ), errors)

    def test_moderation_validation_fails_closed_when_action_alias_is_passed_to_helper(self):
        cases = (
            """async def invoke(callback):
    await callback()
@bot.tree.command(name="ban")
async def ban(interaction, member):
    callback = member.ban
    await invoke(callback)
""",
            """async def invoke(callback):
    await callback()
@bot.tree.command(name="ban")
async def ban(interaction, member):
    callback = member.ban
    action = callback
    await invoke(action)
""",
            """import functools
async def invoke(callback):
    await callback()
@bot.tree.command(name="ban")
async def ban(interaction, member):
    callback = member.ban
    await invoke(functools.partial(callback))
""",
            """async def invoke(callbacks):
    await callbacks[0]()
@bot.tree.command(name="ban")
async def ban(interaction, member):
    callbacks = [member.ban]
    await invoke(callbacks)
""",
            """async def invoke(callbacks):
    await callbacks["ban"]()
@bot.tree.command(name="ban")
async def ban(interaction, member):
    callbacks = {"ban": member.ban}
    await invoke(callbacks)
""",
            """async def invoke(callback):
    await callback()
@bot.tree.command(name="ban")
async def ban(interaction, member):
    callbacks = (member.ban,)
    await invoke(callbacks[0])
""",
            """@bot.tree.command(name="ban")
async def ban(interaction, member):
    callbacks = [member.ban]
    callbacks.pop()()
""",
        )
        for source in cases:
            with self.subTest(source=source):
                files = self.valid_files()
                files["main.py"] += chr(10) + source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /ban не має повного захисту" in error
                    for error in errors
                ), errors)

    def test_moderation_validation_traces_default_action_alias_inside_nested_helper(self):
        files = self.valid_files()
        files["main.py"] += (
            "\n@bot.tree.command(name=\"ban\")\n"
            "async def ban(interaction, member):\n"
            "    async def perform(action=member.ban):\n"
            "        await action()\n"
            "    await perform()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /ban не має повного захисту" in error
            for error in errors
        ), errors)

    def test_moderation_validation_traces_action_alias_inside_helper(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def perform_ban(member):\n"
            "    action = member.ban\n"
            "    await action()\n"
            "@bot.tree.command(name=\"ban\")\n"
            "async def ban(interaction, member):\n"
            "    await perform_ban(member)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /ban не має повного захисту" in error
            for error in errors
        ), errors)

    def test_moderation_validation_traces_action_aliases_captured_by_nested_helpers(self):
        cases = (
            """@bot.tree.command(name="ban")
async def ban(interaction, member):
    action = member.ban
    async def invoke():
        await action()
    await invoke()
""",
            """@bot.tree.command(name="ban")
async def ban(interaction, member):
    action = member.ban
    async def outer():
        async def inner():
            await action()
        await inner()
    await outer()
""",
            """@bot.tree.command(name="ban")
async def ban(interaction, member):
    callbacks = [member.ban]
    async def invoke():
        await callbacks[0]()
    await invoke()
""",
        )
        for source in cases:
            with self.subTest(source=source):
                files = self.valid_files()
                files["main.py"] += chr(10) + source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /ban не має повного захисту" in error
                    for error in errors
                ), errors)

    def test_moderation_validation_ignores_safe_helper_calls(self):
        files = self.valid_files()
        files["main.py"] += (
            "\ndef format_audit_entry(member):\n"
            "    return str(member.id)\n"
            "@bot.tree.command(name=\"ban\")\n"
            "async def ban(interaction, member):\n"
            "    async def unused_helper(target):\n"
            "        await target.ban()\n"
            "    format_audit_entry(member)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertFalse(any(
            "Команда /ban не має повного захисту" in error
            for error in errors
        ), errors)

    def test_clear_validation_traces_dynamic_purge_dispatch(self):
        cases = (
            "    await getattr(interaction.channel, 'purge')(limit=count)\n",
            "    purge = getattr(interaction.channel, 'purge')\n"
            "    await purge(limit=count)\n",
            "    purge = interaction.channel.purge\n"
            "    await purge(limit=count)\n",
        )
        for body in cases:
            with self.subTest(body=body):
                files = self.valid_files()
                files["main.py"] += (
                    "\n@bot.tree.command(name='clear')\n"
                    "async def clear(interaction, count):\n"
                    + body
                )
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /clear має блокувати кількість поза межами 1–100" in error
                    for error in errors
                ), errors)

    def test_clear_validation_traces_operator_attrgetter_purge(self):
        cases = (
            "    await operator.attrgetter('purge')(interaction.channel)(limit=count)\n",
            "    purge = operator.attrgetter('purge')(interaction.channel)\n"
            "    await purge(limit=count)\n",
            "    from operator import attrgetter\n"
            "    purge = attrgetter('purge')(interaction.channel)\n"
            "    await purge(limit=count)\n",
        )
        for body in cases:
            with self.subTest(body=body):
                files = self.valid_files()
                files["main.py"] += (
                    "\nimport operator\n"
                    "@bot.tree.command(name='clear')\n"
                    "async def clear(interaction, count):\n"
                    + body
                )
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /clear має блокувати кількість поза межами 1–100" in error
                    for error in errors
                ), errors)

    def test_clear_validation_traces_operator_methodcaller_purge(self):
        cases = (
            "    await operator.methodcaller('purge', limit=count)(interaction.channel)\n",
            "    purge = operator.methodcaller('purge', limit=count)\n"
            "    await purge(interaction.channel)\n",
            "    from operator import methodcaller\n"
            "    purge = methodcaller('purge', limit=count)\n"
            "    await purge(interaction.channel)\n",
        )
        for body in cases:
            with self.subTest(body=body):
                files = self.valid_files()
                files["main.py"] += (
                    "\nimport operator\n"
                    "@bot.tree.command(name='clear')\n"
                    "async def clear(interaction, count):\n"
                    + body
                )
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /clear має блокувати кількість поза межами 1–100" in error
                    for error in errors
                ), errors)

    def test_clear_validation_traces_functools_partial_purge(self):
        cases = (
            "    await functools.partial(interaction.channel.purge, limit=count)()\n",
            "    purge = functools.partial(interaction.channel.purge, limit=count)\n"
            "    await purge()\n",
            "    from functools import partial\n"
            "    purge = partial(interaction.channel.purge, limit=count)\n"
            "    await purge()\n",
        )
        for body in cases:
            with self.subTest(body=body):
                files = self.valid_files()
                files["main.py"] += (
                    "\nimport functools\n"
                    "@bot.tree.command(name='clear')\n"
                    "async def clear(interaction, count):\n"
                    + body
                )
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /clear має блокувати кількість поза межами 1–100" in error
                    for error in errors
                ), errors)

    def test_clear_validation_traces_purge_callbacks_stored_in_containers(self):
        cases = (
            "@bot.tree.command(name='clear')\n"
            "async def clear(interaction, count):\n"
            "    callbacks = []\n"
            "    callbacks.append(interaction.channel.purge)\n"
            "    await callbacks.pop()(limit=count)\n",
            "@bot.tree.command(name='clear')\n"
            "async def clear(interaction, count):\n"
            "    callbacks = {}\n"
            "    callbacks.update({'purge': interaction.channel.purge})\n"
            "    await callbacks.get('purge')(limit=count)\n",
            "async def perform(channel, count):\n"
            "    callbacks = [channel.purge]\n"
            "    await callbacks.pop()(limit=count)\n"
            "@bot.tree.command(name='clear')\n"
            "async def clear(interaction, count):\n"
            "    await perform(interaction.channel, count)\n",
        )
        for source in cases:
            with self.subTest(source=source):
                files = self.valid_files()
                files["main.py"] += "\n" + source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /clear має блокувати кількість поза межами 1–100" in error
                    for error in errors
                ), errors)

    def test_clear_validation_traces_dynamic_purge_alias_inside_helper(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def perform_purge(channel, count):\n"
            "    purge = getattr(channel, 'purge')\n"
            "    await purge(limit=count)\n"
            "@bot.tree.command(name='clear')\n"
            "async def clear(interaction, channel, count):\n"
            "    await perform_purge(channel, count)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /clear має блокувати кількість поза межами 1–100" in error
            for error in errors
        ), errors)

    def test_clear_validation_fails_closed_on_dynamic_channel_getattr_dispatch(self):
        cases = (
            "@bot.tree.command(name='clear')\n"
            "async def clear(interaction, count, method_name):\n"
            "    await getattr(interaction.channel, method_name)(limit=count)\n",
            "async def clear(interaction, count, method_name):\n"
            "    channel = getattr(interaction, 'channel')\n"
            "    await getattr(channel, method_name)(limit=count)\n",
            "@bot.tree.command(name='clear')\n"
            "async def clear(interaction, count, method_name):\n"
            "    resolve = getattr\n"
            "    await resolve(interaction.channel, method_name)(limit=count)\n",
            "@bot.tree.command(name='clear')\n"
            "async def clear(interaction, count, method_name):\n"
            "    channel = interaction.channel\n"
            "    await getattr(channel, method_name)(limit=count)\n",
            "@bot.tree.command(name='clear')\n"
            "async def clear(interaction, target: discord.TextChannel, count, method_name):\n"
            "    await getattr(target, method_name)(limit=count)\n",
            "async def perform_purge(callback, count):\n"
            "    await callback(limit=count)\n"
            "@bot.tree.command(name='clear')\n"
            "async def clear(interaction, count, method_name):\n"
            "    await perform_purge(getattr(interaction.channel, method_name), count)\n",
        )
        for source in cases:
            with self.subTest(source=source):
                files = self.valid_files()
                files["main.py"] += "\n" + source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /clear має блокувати кількість поза межами 1–100" in error
                    for error in errors
                ), errors)

    def test_clear_validation_traces_builtin_getattr_purge_callbacks_forwarded_to_helpers(self):
        cases = (
            "async def perform_purge(callback, count):\n"
            "    await callback(limit=count)\n"
            "@bot.tree.command(name='clear')\n"
            "async def clear(interaction, count):\n"
            "    import builtins\n"
            "    await perform_purge(builtins.getattr(interaction.channel, 'purge'), count)\n",
            "async def perform_purge(callback, count):\n"
            "    await callback(limit=count)\n"
            "@bot.tree.command(name='clear')\n"
            "async def clear(interaction, count):\n"
            "    from builtins import getattr as resolve\n"
            "    await perform_purge(resolve(interaction.channel, 'purge'), count)\n",
            "async def perform_purge(callback, count):\n"
            "    await callback(limit=count)\n"
            "@bot.tree.command(name='clear')\n"
            "async def clear(interaction, count):\n"
            "    import builtins\n"
            "    get = builtins.getattr\n"
            "    await perform_purge(get(interaction.channel, 'purge'), count)\n",
        )
        for source in cases:
            with self.subTest(source=source):
                files = self.valid_files()
                files["main.py"] += "\n" + source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /clear має блокувати кількість поза межами 1–100" in error
                    for error in errors
                ), errors)

    def test_clear_validation_traces_getattr_purge_callbacks_forwarded_to_helpers(self):
        cases = (
            "async def perform_purge(callback, count):\n"
            "    await callback(limit=count)\n"
            "@bot.tree.command(name='clear')\n"
            "async def clear(interaction, count):\n"
            "    await perform_purge(getattr(interaction.channel, 'purge'), count)\n",
            "async def perform_purge(*, callback, count):\n"
            "    await callback(limit=count)\n"
            "@bot.tree.command(name='clear')\n"
            "async def clear(interaction, count):\n"
            "    await perform_purge(callback=getattr(interaction.channel, 'purge'), count=count)\n",
        )
        for source in cases:
            with self.subTest(source=source):
                files = self.valid_files()
                files["main.py"] += "\n" + source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /clear має блокувати кількість поза межами 1–100" in error
                    for error in errors
                ), errors)

    def test_clear_validation_traces_purge_callbacks_forwarded_to_helpers(self):
        cases = (
            "async def perform_purge(callback, count):\n"
            "    await callback(limit=count)\n"
            "@bot.tree.command(name='clear')\n"
            "async def clear(interaction, count):\n"
            "    await perform_purge(interaction.channel.purge, count)\n",
            "async def perform_purge(*, callback, count):\n"
            "    await callback(limit=count)\n"
            "@bot.tree.command(name='clear')\n"
            "async def clear(interaction, count):\n"
            "    await perform_purge(callback=interaction.channel.purge, count=count)\n",
        )
        for source in cases:
            with self.subTest(source=source):
                files = self.valid_files()
                files["main.py"] += "\n" + source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /clear має блокувати кількість поза межами 1–100" in error
                    for error in errors
                ), errors)

    def test_clear_validation_traces_purge_through_helper_calls(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def purge_messages(channel):\n"
            "    await channel.purge(limit=10, bulk=True)\n"
            "@bot.tree.command(name=\"clear\")\n"
            "async def clear(interaction, channel):\n"
            "    await purge_messages(channel)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /clear має блокувати кількість поза межами 1–100" in error
            for error in errors
        ), errors)

    def test_clear_validation_traces_nested_purge_helper(self):
        files = self.valid_files()
        files["main.py"] += (
            "\n@bot.tree.command(name=\"clear\")\n"
            "async def clear(interaction, channel, count):\n"
            "    async def perform_purge(target):\n"
            "        await target.purge(limit=count)\n"
            "    await perform_purge(channel)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /clear має блокувати кількість поза межами 1–100" in error
            for error in errors
        ), errors)

    def test_unban_validation_rejects_nested_helper_unban(self):
        files = self.valid_files()
        files["main.py"] += (
            "\n@bot.tree.command(name=\"unban\")\n"
            "async def unban(interaction, member):\n"
            "    async def perform_unban(guild, target):\n"
            "        await guild.unban(target)\n"
            "    await perform_unban(interaction.guild, member)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /unban має виконати interaction.guild.fetch_ban()" in error
            for error in errors
        ), errors)

    def test_unban_validation_rejects_helper_mediated_unban(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def perform_unban(guild, member):\n"
            "    await guild.unban(member)\n"
            "@bot.tree.command(name=\"unban\")\n"
            "async def unban(interaction, member):\n"
            "    await perform_unban(interaction.guild, member)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /unban має виконати interaction.guild.fetch_ban()" in error
            for error in errors
        ), errors)

    def test_duplicate_registered_ban_handlers_fail_closed(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nclass FirstModerationCog:\n"
            "    @bot.tree.command(name=\"ban\")\n"
            "    async def first_ban(self, interaction, member):\n"
            "        await member.ban()\n"
            "class SecondModerationCog:\n"
            "    @bot.tree.command(name=\"ban\")\n"
            "    async def second_ban(self, interaction, member):\n"
            "        await member.ban()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /ban має неоднозначні обробники" in error
            for error in errors
        ), errors)

    def test_nested_function_named_ban_is_not_a_registered_command(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def unrelated_wrapper():\n"
            "    async def ban(interaction, member):\n"
            "        await member.ban()\n"
            "    return None\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertFalse(any(
            "Команда /ban не має повного захисту" in error
            for error in errors
        ), errors)

    def test_moderation_validation_uses_registered_command_name_not_python_name(self):
        cases = (
            (
                'async def ban():\n'
                '    return None\n'
                '@bot.tree.command(name="ban")\n'
                'async def remove_member(interaction, member):\n'
                '    await member.ban()\n',
                "Команда /ban",
            ),
            (
                '@bot.tree.command(name="clear")\n'
                'async def wipe_messages(interaction, channel, count):\n'
                '    await channel.purge(limit=count, bulk=True)\n',
                "Команда /clear",
            ),
            (
                '@bot.command("ban")\n'
                'async def remove_member(ctx, member):\n'
                '    await member.ban()\n',
                "Команда /ban",
            ),
            (
                'from discord.ext.commands import command\n'
                '@command(name="ban")\n'
                'async def remove_member(ctx, member):\n'
                '    await member.ban()\n',
                "Команда /ban",
            ),
            (
                'from discord.ext.commands import hybrid_command\n'
                '@hybrid_command("ban")\n'
                'async def remove_member(ctx, member):\n'
                '    await member.ban()\n',
                "Команда /ban",
            ),
            (
                'from discord.app_commands import command as slash_command\n'
                '@slash_command(name="ban")\n'
                'async def remove_member(interaction, member):\n'
                '    await member.ban()\n',
                "Команда /ban",
            ),
            (
                'register_moderation = bot.tree.command\n'
                '@register_moderation(name="ban")\n'
                'async def remove_member(interaction, member):\n'
                '    await member.ban()\n',
                "Команда /ban",
            ),
            (
                'register_moderation = bot.command\n'
                'register_alias = register_moderation\n'
                '@register_alias("ban")\n'
                'async def remove_member(ctx, member):\n'
                '    await member.ban()\n',
                "Команда /ban",
            ),
            (
                'COMMAND_NAME = "ban"\n'
                '@bot.tree.command(name=COMMAND_NAME)\n'
                'async def remove_member(interaction, member):\n'
                '    await member.ban()\n',
                "динамічну назву неможливо безпечно перевірити",
            ),
            (
                'COMMAND_NAME = "ban"\n'
                '@bot.command(COMMAND_NAME)\n'
                'async def remove_member(ctx, member):\n'
                '    await member.ban()\n',
                "динамічну назву неможливо безпечно перевірити",
            ),
            (
                'class ModerationCog:\n'
                '    register = bot.tree.command\n'
                '    @register(name="ban")\n'
                '    async def remove_member(self, interaction, member):\n'
                '        await member.ban()\n',
                "Команда /ban",
            ),
            (
                '@bot.tree.command(name="unban")\n'
                'async def restore_member(interaction, user_id):\n'
                '    await interaction.guild.unban(user_id)\n',
                "Команда /unban",
            ),
        )
        for handler, expected_error in cases:
            with self.subTest(expected_error=expected_error):
                files = self.valid_files()
                files["main.py"] += "\n" + handler
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(expected_error in error for error in errors), errors)



    def test_moderation_validation_traces_class_method_helper_calls(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nclass ModerationCog:\n"
            "    @bot.tree.command(name='ban')\n"
            "    async def ban(self, interaction, member):\n"
            "        await self.perform_ban(member)\n"
            "    async def perform_ban(self, member):\n"
            "        await member.ban()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /ban не має повного захисту" in error
            for error in errors
        ), errors)

    def test_clear_validation_traces_class_method_purge_helpers(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nclass ModerationCog:\n"
            "    @bot.tree.command(name='clear')\n"
            "    async def clear(self, interaction, channel, count):\n"
            "        await self.perform_purge(channel, count)\n"
            "    async def perform_purge(self, channel, count):\n"
            "        await channel.purge(limit=count)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /clear має блокувати кількість поза межами 1–100" in error
            for error in errors
        ), errors)

    def test_unban_validation_traces_class_method_unban_helpers(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nclass ModerationCog:\n"
            "    @bot.tree.command(name='unban')\n"
            "    async def unban(self, interaction, member):\n"
            "        await self.perform_unban(interaction.guild, member)\n"
            "    async def perform_unban(self, guild, member):\n"
            "        await guild.unban(member)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /unban має виконати interaction.guild.fetch_ban()" in error
            for error in errors
        ), errors)




    def test_moderation_validation_traces_aliased_cog_helper_methods(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nclass ModerationCog:\n"
            "    @bot.tree.command(name='ban')\n"
            "    async def ban(self, interaction, member):\n"
            "        helper = self.perform_ban\n"
            "        await helper(member)\n"
            "    async def perform_ban(self, member):\n"
            "        await member.ban()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /ban не має повного захисту" in error
            for error in errors
        ), errors)



    def test_moderation_validation_traces_getattr_cog_helper_methods(self):
        cases = (
            "        await getattr(self, 'perform_ban')(member)\n",
            "        helper = getattr(self, 'perform_ban')\n"
            "        await helper(member)\n",
        )
        for body in cases:
            with self.subTest(body=body):
                files = self.valid_files()
                files["main.py"] += (
                    "\nclass ModerationCog:\n"
                    "    @bot.tree.command(name='ban')\n"
                    "    async def ban(self, interaction, member):\n"
                    + body
                    + "    async def perform_ban(self, member):\n"
                    "        await member.ban()\n"
                )
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /ban не має повного захисту" in error
                    for error in errors
                ), errors)



    def test_moderation_validation_fails_closed_on_dynamic_cog_dispatch(self):
        cases = (
            "        method_name = 'perform_ban'\n"
            "        await getattr(self, method_name)(member)\n",
            "        method_name = 'perform_ban'\n"
            "        await self.__getattribute__(method_name)(member)\n",
            "        method_name = 'perform_ban'\n"
            "        get_method = getattr\n"
            "        await get_method(self, method_name)(member)\n",
            "        import builtins\n"
            "        method_name = 'perform_ban'\n"
            "        await builtins.getattr(self, method_name)(member)\n",
            "        method_name = 'perform_ban'\n"
            "        get_method = self.__getattribute__\n"
            "        await get_method(method_name)(member)\n",
            "        method_name = 'perform_ban'\n"
            "        resolve = object.__getattribute__\n"
            "        await resolve(self, method_name)(member)\n",
            "        method_name = 'perform_ban'\n"
            "        resolve = type(self).__getattribute__\n"
            "        await resolve(self, method_name)(member)\n",
            "        method_name = 'perform_ban'\n"
            "        resolve = getattr(object, '__getattribute__')\n"
            "        await resolve(self, method_name)(member)\n",
            "        method_name = 'perform_ban'\n"
            "        resolve = getattr(self, '__getattribute__')\n"
            "        await resolve(method_name)(member)\n",
            "        method_name = 'perform_ban'\n"
            "        resolve = getattr(type(self), '__getattribute__')\n"
            "        await resolve(self, method_name)(member)\n",
            "        import operator\n"
            "        attribute_name = 'ban'\n"
            "        action = operator.attrgetter(attribute_name)(member)\n"
            "        await action()\n",
            "        import operator\n"
            "        action = operator.attrgetter('moderation.ban')(member)\n"
            "        await action()\n",
            "        import operator\n"
            "        await operator.methodcaller('ban')(member)\n",
            "        import operator\n"
            "        action = operator.methodcaller('ban')\n"
            "        await action(member)\n",
            "        from operator import methodcaller as call_method\n"
            "        method_name = 'ban'\n"
            "        action = call_method(method_name)\n"
            "        await action(member)\n",
            "        import operator\n"
            "        action = operator.attrgetter('ban')(member)\n"
            "        await action(reason='test')\n",
            "        import operator\n"
            "        get_action = operator.attrgetter('ban')\n"
            "        action = get_action(member)\n"
            "        await action(reason='test')\n",
            "        from operator import attrgetter as get_attr\n"
            "        get_action = get_attr('ban')\n"
            "        await get_action(member)(reason='test')\n",
            "        await type(self).perform_ban(member)\n",
            "        import operator\n"
            "        _name, action = operator.attrgetter('name', 'ban')(member)\n"
            "        await action(reason='test')\n",
            "        await ModerationCog.perform_ban(member)\n",
            "        callbacks = [member.ban]\n"
            "        await callbacks[0]()\n",
            "        callbacks = {}\n"
            "        callbacks['ban'] = member.ban\n"
            "        await callbacks.pop('ban')()\n",
            "        callbacks = []\n"
            "        callbacks.append(member.ban)\n"
            "        await callbacks.pop()()\n",
            "        callbacks = []\n"
            "        callbacks.extend([member.ban])\n"
            "        await callbacks[0]()\n",
            "        callbacks = []\n"
            "        callbacks += [member.ban]\n"
            "        await callbacks[0]()\n",
            "        callbacks = {}\n"
            "        callbacks |= {'ban': member.ban}\n"
            "        await callbacks['ban']()\n",
            "        callbacks = object()\n"
            "        setattr(callbacks, 'handler', member.ban)\n"
            "        await getattr(callbacks, 'handler')()\n",
            "        callbacks = object()\n"
            "        setattr(callbacks, dynamic_name, member.ban)\n"
            "        await getattr(callbacks, dynamic_name)()\n",
        )
        for body in cases:
            with self.subTest(body=body):
                files = self.valid_files()
                files["main.py"] += (
                    "\nclass ModerationCog:\n"
                    "    @bot.tree.command(name='ban')\n"
                    "    async def ban(self, interaction, member):\n"
                    + body
                    + "    async def perform_ban(self, member):\n"
                    "        await member.ban()\n"
                )
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /ban не має повного захисту" in error
                    for error in errors
                ), errors)

    def test_clear_validation_traces_getattr_cog_purge_helpers(self):
        cases = (
            "        await getattr(self, 'perform_purge')(channel, count)\n",
            "        helper = getattr(self, 'perform_purge')\n"
            "        await helper(channel, count)\n",
        )
        for body in cases:
            with self.subTest(body=body):
                files = self.valid_files()
                files["main.py"] += (
                    "\nclass ModerationCog:\n"
                    "    @bot.tree.command(name='clear')\n"
                    "    async def clear(self, interaction, channel, count):\n"
                    + body
                    + "    async def perform_purge(self, channel, count):\n"
                    "        await channel.purge(limit=count)\n"
                )
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /clear має блокувати кількість поза межами 1–100" in error
                    for error in errors
                ), errors)

    def test_unban_validation_fails_closed_on_unknown_dynamic_guild_method(self):
        cases = (
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member, method_name):\n"
            "    await getattr(interaction.guild, method_name)(member)\n",
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member, method_name):\n"
            "    action = getattr(interaction.guild, method_name)\n"
            "    await action(member)\n",
            "async def perform(guild, member, method_name):\n"
            "    action = getattr(guild, method_name)\n"
            "    await action(member)\n"
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member, method_name):\n"
            "    await perform(interaction.guild, member, method_name)\n",
            "async def perform(server, member, method_name):\n"
            "    action = getattr(server, method_name)\n"
            "    await action(member)\n"
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member, method_name):\n"
            "    await perform(interaction.guild, member, method_name)\n",
            "async def first(guild, member, method_name):\n"
            "    async def second(server, target, method_name):\n"
            "        action = getattr(server, method_name)\n"
            "        await action(target)\n"
            "    await second(guild, member, method_name)\n"
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member, method_name):\n"
            "    await first(interaction.guild, member, method_name)\n",
            "async def perform(*, server, member, method_name):\n"
            "    action = getattr(server, method_name)\n"
            "    await action(member)\n"
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member, method_name):\n"
            "    await perform(server=interaction.guild, member=member, method_name=method_name)\n",
            "async def perform(guild, member, method_name):\n"
            "    target = guild\n"
            "    resolve = getattr\n"
            "    await resolve(target, method_name)(member)\n"
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member, method_name):\n"
            "    await perform(interaction.guild, member, method_name)\n",
        )
        for source in cases:
            with self.subTest(source=source):
                files = self.valid_files()
                files["main.py"] += "\n" + source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /unban має виконати interaction.guild.fetch_ban()" in error
                    for error in errors
                ), errors)

    def test_unban_validation_fails_closed_on_dynamic_guild_unban_dispatch(self):
        cases = (
            "    await getattr(interaction.guild, 'unban')(member)\n",
            "    action = getattr(interaction.guild, 'unban')\n"
            "    await action(member)\n",
            "    import builtins\n"
            "    await builtins.getattr(interaction.guild, 'unban')(member)\n",
            "    from builtins import getattr as resolve\n"
            "    action = resolve(interaction.guild, 'unban')\n"
            "    await action(member)\n",
        )
        for body in cases:
            with self.subTest(body=body):
                files = self.valid_files()
                files["main.py"] += (
                    "\n@bot.tree.command(name='unban')\n"
                    "async def unban(interaction, member):\n"
                    + body
                )
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /unban має виконати interaction.guild.fetch_ban()" in error
                    for error in errors
                ), errors)

    def test_unban_validation_fails_closed_when_helper_receives_unban_callback(self):
        cases = (
            "async def invoke(callback, member):\n"
            "    await callback(member)\n"
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member):\n"
            "    await invoke(interaction.guild.unban, member)\n",
            "async def invoke(callback, member):\n"
            "    await callback(member)\n"
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member):\n"
            "    action = interaction.guild.unban\n"
            "    await invoke(action, member)\n",
            "async def invoke(callback, member):\n"
            "    await callback(member)\n"
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member):\n"
            "    callbacks = [interaction.guild.unban]\n"
            "    await invoke(callbacks[0], member)\n",
        )
        for source in cases:
            with self.subTest(source=source):
                files = self.valid_files()
                files["main.py"] += "\n" + source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /unban має виконати interaction.guild.fetch_ban()" in error
                    for error in errors
                ), errors)

    def test_unban_validation_traces_getattr_cog_unban_helpers(self):
        cases = (
            "        await getattr(self, 'perform_unban')(interaction.guild, member)\n",
            "        helper = getattr(self, 'perform_unban')\n"
            "        await helper(interaction.guild, member)\n",
        )
        for body in cases:
            with self.subTest(body=body):
                files = self.valid_files()
                files["main.py"] += (
                    "\nclass ModerationCog:\n"
                    "    @bot.tree.command(name='unban')\n"
                    "    async def unban(self, interaction, member):\n"
                    + body
                    + "    async def perform_unban(self, guild, member):\n"
                    "        await guild.unban(member)\n"
                )
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /unban має виконати interaction.guild.fetch_ban()" in error
                    for error in errors
                ), errors)

    def test_moderation_validation_traces_functools_partial_aliases(self):
        cases = (
            "        from functools import partial as defer\n"
            "        action = defer(member.ban)\n"
            "        await action()\n",
            "        import functools as ft\n"
            "        action = ft.partial(member.ban)\n"
            "        await action()\n",
            "        from functools import partial as defer\n"
            "        await defer(member.ban)()\n",
        )
        for body in cases:
            with self.subTest(body=body):
                files = self.valid_files()
                files["main.py"] += (
                    "\n@bot.tree.command(name='ban')\n"
                    "async def ban(interaction, member):\n"
                    + body
                )
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /ban не має повного захисту" in error
                    for error in errors
                ), errors)


    def test_moderation_validation_traces_class_helper_container_iteration(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nclass ModerationCog:\n"
            "    @bot.tree.command(name='ban')\n"
            "    async def ban(self, interaction, member):\n"
            "        await self.perform_ban(member)\n"
            "    async def perform_ban(self, member):\n"
            "        callbacks = [member.ban]\n"
            "        for callback in callbacks:\n"
            "            await callback()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /ban не має повного захисту" in error
            for error in errors
        ), errors)

    def test_clear_validation_traces_class_helper_container_iteration(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nclass ModerationCog:\n"
            "    @bot.tree.command(name='clear')\n"
            "    async def clear(self, interaction, channel, count):\n"
            "        await self.perform_purge(channel, count)\n"
            "    async def perform_purge(self, channel, count):\n"
            "        callbacks = [channel.purge]\n"
            "        for purge in callbacks:\n"
            "            await purge(limit=count)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /clear має блокувати кількість поза межами 1–100" in error
            for error in errors
        ), errors)

    def test_moderation_validation_traces_callbacks_iterated_from_containers(self):
        cases = (
            "async def invoke(member):\n"
            "    callbacks = [member.ban]\n"
            "    for callback in callbacks:\n"
            "        await callback()\n"
            "@bot.tree.command(name='ban')\n"
            "async def ban(interaction, member):\n"
            "    await invoke(member)\n",
            "async def invoke(member):\n"
            "    callbacks = {'ban': member.ban}\n"
            "    for callback in callbacks.values():\n"
            "        await callback()\n"
            "@bot.tree.command(name='ban')\n"
            "async def ban(interaction, member):\n"
            "    await invoke(member)\n",
            "async def invoke(member):\n"
            "    callbacks = dict(ban=member.ban)\n"
            "    for callback in callbacks.values():\n"
            "        await callback()\n"
            "@bot.tree.command(name='ban')\n"
            "async def ban(interaction, member):\n"
            "    await invoke(member)\n",
        )
        for source in cases:
            with self.subTest(source=source):
                files = self.valid_files()
                files["main.py"] += "\n" + source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /ban не має повного захисту" in error
                    for error in errors
                ), errors)

    def test_clear_validation_traces_purge_callbacks_iterated_from_containers(self):
        cases = (
            "@bot.tree.command(name='clear')\n"
            "async def clear(interaction, count):\n"
            "    callbacks = [interaction.channel.purge]\n"
            "    for purge in callbacks:\n"
            "        await purge(limit=count)\n",
            "async def perform(channel, count):\n"
            "    callbacks = [channel.purge]\n"
            "    for purge in callbacks:\n"
            "        await purge(limit=count)\n"
            "@bot.tree.command(name='clear')\n"
            "async def clear(interaction, count):\n"
            "    await perform(interaction.channel, count)\n",
            "async def perform(channel, count):\n"
            "    callbacks = {'purge': channel.purge}\n"
            "    for purge in callbacks.values():\n"
            "        await purge(limit=count)\n"
            "@bot.tree.command(name='clear')\n"
            "async def clear(interaction, count):\n"
            "    await perform(interaction.channel, count)\n",
        )
        for source in cases:
            with self.subTest(source=source):
                files = self.valid_files()
                files["main.py"] += "\n" + source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /clear має блокувати кількість поза межами 1–100" in error
                    for error in errors
                ), errors)

    def test_moderation_validation_traces_callbacks_stored_in_containers(self):
        cases = (
            "async def invoke(member):\n"
            "    callbacks = []\n"
            "    callbacks.append(member.ban)\n"
            "    await callbacks.pop()()\n"
            "@bot.tree.command(name='ban')\n"
            "async def ban(interaction, member):\n"
            "    await invoke(member)\n",
            "async def invoke(member):\n"
            "    callbacks = {}\n"
            "    callbacks.update({'ban': member.ban})\n"
            "    await callbacks.get('ban')()\n"
            "@bot.tree.command(name='ban')\n"
            "async def ban(interaction, member):\n"
            "    await invoke(member)\n",
            "async def invoke(member):\n"
            "    callbacks = ([member.ban],)\n"
            "    await callbacks[0][0]()\n"
            "@bot.tree.command(name='ban')\n"
            "async def ban(interaction, member):\n"
            "    await invoke(member)\n",
        )
        for source in cases:
            with self.subTest(source=source):
                files = self.valid_files()
                files["main.py"] += "\n" + source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /ban не має повного захисту" in error
                    for error in errors
                ), errors)

    def test_kick_validation_traces_callbacks_stored_in_containers(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def invoke(member):\n"
            "    callbacks = []\n"
            "    callbacks.append(member.kick)\n"
            "    await callbacks.pop()()\n"
            "@bot.tree.command(name='kick')\n"
            "async def kick(interaction, member):\n"
            "    await invoke(member)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /kick не має повного захисту" in error
            for error in errors
        ), errors)

    def test_moderation_validation_traces_callbacks_passed_to_helpers(self):
        cases = (
            "async def invoke(callback):\n"
            "    await callback()\n"
            "@bot.tree.command(name='ban')\n"
            "async def ban(interaction, member):\n"
            "    await invoke(member.ban)\n",
            "async def invoke(*, callback):\n"
            "    await callback()\n"
            "@bot.tree.command(name='ban')\n"
            "async def ban(interaction, member):\n"
            "    await invoke(callback=member.ban)\n",
            "@bot.tree.command(name='ban')\n"
            "async def ban(interaction, member):\n"
            "    async def invoke(callback):\n"
            "        await callback()\n"
            "    await invoke(member.ban)\n",
            "async def invoke(callback):\n"
            "    action = callback\n"
            "    await action()\n"
            "@bot.tree.command(name='ban')\n"
            "async def ban(interaction, member):\n"
            "    await invoke(member.ban)\n",
        )
        for source in cases:
            with self.subTest(source=source):
                files = self.valid_files()
                files["main.py"] += "\n" + source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /ban не має повного захисту" in error
                    for error in errors
                ), errors)


    def test_moderation_validation_traces_builtins_getattr_aliases_inside_helpers(self):
        cases = (
            (
                "import builtins\n"
                "async def perform(member):\n"
                "    action = builtins.getattr(member, 'ban')\n"
                "    await action()\n"
                "@bot.tree.command(name='ban')\n"
                "async def ban(interaction, member):\n"
                "    await perform(member)\n"
            ),
            (
                "from builtins import getattr as resolve\n"
                "async def perform(member):\n"
                "    action = resolve(member, 'ban')\n"
                "    await action()\n"
                "@bot.tree.command(name='ban')\n"
                "async def ban(interaction, member):\n"
                "    await perform(member)\n"
            ),
            (
                "import builtins\n"
                "get = builtins.getattr\n"
                "async def perform(member):\n"
                "    action = get(member, 'ban')\n"
                "    await action()\n"
                "@bot.tree.command(name='ban')\n"
                "async def ban(interaction, member):\n"
                "    await perform(member)\n"
            ),
            (
                "import builtins\n"
                "@bot.tree.command(name='ban')\n"
                "async def ban(interaction, member):\n"
                "    async def perform():\n"
                "        action = builtins.getattr(member, 'ban')\n"
                "        await action()\n"
                "    await perform()\n"
            ),
        )
        for source in cases:
            with self.subTest(source=source):
                files = self.valid_files()
                files["main.py"] += "\n" + source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /ban не має повного захисту" in error
                    for error in errors
                ), errors)


    def test_unban_validation_traces_dynamic_getattr_inside_reachable_helper(self):
        cases = (
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member, method_name):\n"
            "    guild = getattr(interaction, 'guild')\n"
            "    await getattr(guild, method_name)(member)\n",
            "async def perform(guild, member):\n"
            "    action = getattr(guild, 'unban')\n"
            "    await action(member)\n"
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member):\n"
            "    await perform(interaction.guild, member)\n",
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member, method_name):\n"
            "    async def forward(guild, target):\n"
            "        async def invoke(server, user, method):\n"
            "            action = getattr(server, method)\n"
            "            await action(user)\n"
            "        await invoke(guild, target, method_name)\n"
            "    await forward(interaction.guild, member)\n",
            "import builtins\n"
            "async def perform(guild, member):\n"
            "    action = builtins.getattr(guild, 'unban')\n"
            "    await action(member)\n"
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member):\n"
            "    await perform(interaction.guild, member)\n",
            "async def perform(guild, member):\n"
            "    resolve = getattr\n"
            "    action = resolve(guild, 'unban')\n"
            "    await action(member)\n"
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member):\n"
            "    await perform(interaction.guild, member)\n",
            "import operator\n"
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member):\n"
            "    action = operator.attrgetter('unban')(interaction.guild)\n"
            "    await action(member)\n",
            "import operator\n"
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member):\n"
            "    action = operator.methodcaller('unban', member)\n"
            "    await action(interaction.guild)\n",
            "from operator import attrgetter as resolve\n"
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member):\n"
            "    action = resolve('unban')(interaction.guild)\n"
            "    await action(member)\n",
            "import operator as op\n"
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member):\n"
            "    action = op.methodcaller('unban', member)\n"
            "    await action(interaction.guild)\n",
            "from operator import methodcaller as dispatch\n"
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member):\n"
            "    await dispatch('unban', member)(interaction.guild)\n",
        )
        for source in cases:
            with self.subTest(source=source):
                files = self.valid_files()
                files["main.py"] += "\n" + source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /unban має виконати interaction.guild.fetch_ban()" in error
                    for error in errors
                ), errors)

    def test_unban_validation_fails_closed_on_dynamic_cog_helper_dispatch(self):
        cases = (
            "        await getattr(self, method_name)(interaction.guild, member)\n",
            "        resolve = getattr\n"
            "        await resolve(self, method_name)(interaction.guild, member)\n",
            "        import builtins\n"
            "        await builtins.getattr(self, method_name)(interaction.guild, member)\n",
            "        await self.__getattribute__(method_name)(interaction.guild, member)\n",
            "        await object.__getattribute__(self, method_name)(interaction.guild, member)\n",
            "        await type(self).__getattribute__(self, method_name)(interaction.guild, member)\n",
            "        resolve = self.__getattribute__\n"
            "        await resolve(method_name)(interaction.guild, member)\n",
            "        resolve = object.__getattribute__\n"
            "        await resolve(self, method_name)(interaction.guild, member)\n",
            "        resolve = type(self).__getattribute__\n"
            "        await resolve(self, method_name)(interaction.guild, member)\n",
            "        resolve = getattr(type(self), '__getattribute__')\n"
            "        await resolve(self, method_name)(interaction.guild, member)\n",
            "        resolve = self.__getattribute__\n"
            "        lookup = resolve\n"
            "        await lookup(method_name)(interaction.guild, member)\n",
            "        resolve = getattr(self, '__getattribute__')\n"
            "        await resolve(method_name)(interaction.guild, member)\n",
            "        import builtins\n"
            "        resolve = builtins.getattr(self, '__getattribute__')\n"
            "        await resolve(method_name)(interaction.guild, member)\n",
            "        resolve = getattr(object, '__getattribute__')\n"
            "        await resolve(self, method_name)(interaction.guild, member)\n",
        )
        for body in cases:
            with self.subTest(body=body):
                files = self.valid_files()
                files["main.py"] += (
                    "\nclass ModerationCog:\n"
                    "    @bot.tree.command(name='unban')\n"
                    "    async def unban(self, interaction, member, method_name):\n"
                    + body
                    + "    async def perform_unban(self, guild, member):\n"
                    "        await guild.unban(member)\n"
                )
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /unban має виконати interaction.guild.fetch_ban()" in error
                    for error in errors
                ), errors)

    def test_unban_validation_traces_callbacks_iterated_from_containers(self):
        cases = (
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member):\n"
            "    callbacks = [interaction.guild.unban]\n"
            "    for callback in callbacks:\n"
            "        await callback(member)\n",
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member):\n"
            "    callbacks = {'unban': interaction.guild.unban}\n"
            "    for callback in callbacks.values():\n"
            "        await callback(member)\n",
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member):\n"
            "    callbacks = dict(unban=interaction.guild.unban)\n"
            "    for callback in callbacks.values():\n"
            "        await callback(member)\n",
        )
        for source in cases:
            with self.subTest(source=source):
                files = self.valid_files()
                files["main.py"] += "\n" + source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /unban має виконати interaction.guild.fetch_ban()" in error
                    for error in errors
                ), errors)

    def test_unban_validation_traces_callbacks_added_to_containers(self):
        cases = (
            "async def invoke(callback, member):\n"
            "    await callback(member)\n"
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member):\n"
            "    callbacks = []\n"
            "    callbacks.append(interaction.guild.unban)\n"
            "    await invoke(callbacks[0], member)\n",
            "async def invoke(callback, member):\n"
            "    await callback(member)\n"
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member):\n"
            "    callbacks = {}\n"
            "    callbacks.update({'unban': interaction.guild.unban})\n"
            "    await invoke(callbacks['unban'], member)\n",
        )
        for source in cases:
            with self.subTest(source=source):
                files = self.valid_files()
                files["main.py"] += "\n" + source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /unban має виконати interaction.guild.fetch_ban()" in error
                    for error in errors
                ), errors)

    def test_unban_validation_traces_callback_container_pop_and_get(self):
        cases = (
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member):\n"
            "    callbacks = [interaction.guild.unban]\n"
            "    await callbacks.pop()(member)\n",
            "async def invoke(callbacks, member):\n"
            "    await callbacks.pop()(member)\n"
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member):\n"
            "    callbacks = [interaction.guild.unban]\n"
            "    await invoke(callbacks, member)\n",
            "async def invoke(callbacks, member):\n"
            "    callback = callbacks.get('unban')\n"
            "    await callback(member)\n"
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member):\n"
            "    callbacks = {'unban': interaction.guild.unban}\n"
            "    await invoke(callbacks, member)\n",
        )
        for source in cases:
            with self.subTest(source=source):
                files = self.valid_files()
                files["main.py"] += "\n" + source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /unban має виконати interaction.guild.fetch_ban()" in error
                    for error in errors
                ), errors)

    def test_unban_validation_traces_nested_and_augmented_callback_containers(self):
        cases = (
            "async def invoke(callback, member):\n"
            "    await callback(member)\n"
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member):\n"
            "    callbacks = ([interaction.guild.unban],)\n"
            "    await invoke(callbacks[0][0], member)\n",
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member):\n"
            "    callbacks = []\n"
            "    callbacks += [interaction.guild.unban]\n"
            "    await callbacks.pop()(member)\n",
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member):\n"
            "    callbacks = {}\n"
            "    callbacks |= {'unban': interaction.guild.unban}\n"
            "    await callbacks.pop('unban')(member)\n",
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member):\n"
            "    callbacks = set()\n"
            "    callbacks.add(interaction.guild.unban)\n"
            "    await callbacks.pop()(member)\n",
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member):\n"
            "    callbacks = [interaction.guild.unban]\n"
            "    await next(iter(callbacks))(member)\n",
            "@bot.tree.command(name='unban')\n"
            "async def unban(interaction, member):\n"
            "    callbacks = {'unban': interaction.guild.unban}\n"
            "    await callbacks.popitem()[1](member)\n",
        )
        for source in cases:
            with self.subTest(source=source):
                files = self.valid_files()
                files["main.py"] += "\n" + source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "Команда /unban має виконати interaction.guild.fetch_ban()" in error
                    for error in errors
                ), errors)



    def test_bot1_rejects_missing_offline_self_test_runner(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def run_self_tests():",
            "def missing_self_tests():",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("run_self_tests()" in error for error in errors))

    def test_bot1_rejects_self_test_that_reads_discord_token(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "    assert bot is not None",
            '    assert os.getenv("DISCORD_TOKEN")',
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("не повинен читати DISCORD_TOKEN" in error for error in errors))

    def test_bot1_rejects_gateway_start_inside_self_test(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "    assert bot is not None",
            '    bot.start("not-a-real-token")\n    assert bot is not None',
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("не повинен запускати Gateway" in error for error in errors))

    def test_bot1_rejects_async_self_test_runner(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def run_self_tests():",
            "async def run_self_tests():",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("синхронною функцією" in error for error in errors))

    def test_bot1_rejects_network_request_inside_self_test(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "    assert bot is not None",
            '    requests.get("https://example.invalid")\n    assert bot is not None',
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("мережеві запити" in error for error in errors))

    def test_bot1_rejects_network_request_inside_test_function(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def test_normalize_count():\n",
            "def test_normalize_count():\n"
            "    import requests as http_client\n"
            "    http_client.get('https://example.invalid')\n",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Self-test test_normalize_count()" in error and "http_client.get" in error
            for error in errors
        ), errors)

    def test_bot1_rejects_imported_network_callable_inside_test_function(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def test_normalize_count():\n",
            "def test_normalize_count():\n"
            "    from urllib.request import urlopen as fetch_url\n"
            "    fetch_url('https://example.invalid')\n",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Self-test test_normalize_count()" in error and "fetch_url" in error
            for error in errors
        ), errors)

    def test_bot1_rejects_network_request_in_helper_called_by_test(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def normalize_count(value):\n"
            "    return max(0, min(int(value), 100))",
            "def normalize_count(value):\n"
            "    import requests as http_client\n"
            "    http_client.get('https://example.invalid')\n"
            "    return max(0, min(int(value), 100))",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Self-test test_normalize_count()" in error and "http_client.get" in error
            for error in errors
        ), errors)

    def test_bot1_rejects_reassigned_network_callable_inside_test(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def test_normalize_count():\n",
            "def test_normalize_count():\n"
            "    import requests as http_client\n"
            "    fetch = http_client.get\n"
            "    fetch('https://example.invalid')\n",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Self-test test_normalize_count()" in error and "fetch" in error
            for error in errors
        ), errors)

    def test_bot1_rejects_reassigned_network_module_inside_test(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def test_normalize_count():\n",
            "def test_normalize_count():\n"
            "    import requests as http_client\n"
            "    renamed_client = http_client\n"
            "    renamed_client.get('https://example.invalid')\n",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Self-test test_normalize_count()" in error and "renamed_client.get" in error
            for error in errors
        ), errors)

    def test_bot1_rejects_process_creation_inside_test_function(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def test_normalize_count():\n",
            "def test_normalize_count():\n"
            "    import subprocess as process_runner\n"
            "    process_runner.Popen(['echo', 'unsafe'])\n",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Self-test test_normalize_count()" in error and "Popen" in error
            for error in errors
        ), errors)

    def test_bot1_rejects_process_creation_in_aliased_helper_called_by_test(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def test_normalize_count():\n",
            "def unsafe_helper():\n"
            "    import subprocess as process_runner\n"
            "    process_runner.Popen(['echo', 'unsafe'])\n"
            "def test_normalize_count():\n"
            "    run_helper = unsafe_helper\n"
            "    run_helper()\n",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Self-test test_normalize_count()" in error and "Popen" in error
            for error in errors
        ), errors)

    def test_bot1_rejects_model_client_creation_inside_test_function(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def test_normalize_count():\n",
            "def test_normalize_count():\n"
            "    import groq as llm\n"
            "    llm.Groq(api_key='placeholder')\n",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Self-test test_normalize_count()" in error and "llm.Groq" in error
            for error in errors
        ), errors)

    def test_bot1_rejects_process_creation_inside_self_test(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "    assert bot is not None",
            '    subprocess.Popen(["echo", "unsafe"])\n    assert bot is not None',
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("зовнішні процеси" in error for error in errors))

    def test_bot1_rejects_aliased_process_import_inside_self_test(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "    assert bot is not None",
            "    from subprocess import Popen as launch_process\n    launch_process([\"echo\", \"unsafe\"])\n    assert bot is not None",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("зовнішні процеси" in error for error in errors))

    def test_bot1_rejects_shell_execution_inside_self_test(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "    assert bot is not None",
            '    os.system("echo unsafe")\n    assert bot is not None',
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("зовнішні процеси" in error for error in errors))

    def test_bot1_rejects_aliased_subprocess_check_output_inside_self_test(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "    assert bot is not None",
            "    from subprocess import check_output as capture\n    capture([\"echo\", \"unsafe\"])\n    assert bot is not None",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("зовнішні процеси" in error for error in errors))

    def test_bot1_rejects_reflective_process_lookup_inside_self_test(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "    assert bot is not None",
            '    getattr(os, "system")("echo unsafe")\n    assert bot is not None',
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("зовнішні процеси" in error for error in errors))

    def test_bot1_rejects_aliased_process_callable_inside_self_test(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "    assert bot is not None",
            '    launch = os.system\n    launch("echo unsafe")\n    assert bot is not None',
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("зовнішні процеси" in error for error in errors))

    def test_bot1_rejects_process_lookup_through_module_dictionary(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "    assert bot is not None",
            '    os.__dict__["system"]("echo unsafe")\n    assert bot is not None',
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("зовнішні процеси" in error for error in errors))

    def test_bot1_rejects_dynamic_code_execution_inside_self_test(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "    assert bot is not None",
            '    eval("1 + 1")\n    assert bot is not None',
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("зовнішні процеси" in error for error in errors))

    def test_bot1_rejects_self_test_runner_nested_inside_another_function(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def run_self_tests():",
            "def wrapper():\n    def run_self_tests():",
        ).replace(
            "    assert bot is not None",
            "        assert bot is not None",
        ).replace(
            "    assert callable(health_handler)",
            "        assert callable(health_handler)",
        ).replace(
            "    assert callable(main)",
            "        assert callable(main)",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("run_self_tests()" in error for error in errors))

    def test_bot1_rejects_self_test_cli_without_sys_argv(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            '"--self-test" in sys.argv',
            '"--self-test" in os.environ',
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("sys.argv" in error for error in errors))

    def test_bot1_rejects_missing_self_test_cli_branch(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace("--self-test", "--offline-check")
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("--self-test" in error for error in errors))


    def test_bot1_rejects_network_client_alias_created_at_module_scope(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def test_normalize_count():\n",
            "import requests as http_client\n"
            "shared_session = http_client.Session()\n"
            "def test_normalize_count():\n"
            "    shared_session.get('https://example.invalid')\n",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Self-test test_normalize_count()" in error and "shared_session.get" in error
            for error in errors
        ), errors)

    def test_bot1_rejects_imported_network_factory_alias_created_at_module_scope(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def test_normalize_count():\n",
            "from requests import Session as make_session\n"
            "create_session = make_session\n"
            "shared_session = create_session()\n"
            "def test_normalize_count():\n"
            "    shared_session.get('https://example.invalid')\n",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Self-test test_normalize_count()" in error and "shared_session.get" in error
            for error in errors
        ), errors)

    def test_bot1_rejects_requests_session_factory_inside_test_function(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def test_normalize_count():\n",
            "def test_normalize_count():\n"
            "    import requests as http_client\n"
            "    http_client.session().get('https://example.invalid')\n",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Self-test test_normalize_count()" in error and "session" in error
            for error in errors
        ), errors)

    def test_bot1_rejects_urllib3_pool_manager_inside_test_function(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def test_normalize_count():\n",
            "def test_normalize_count():\n"
            "    import urllib3 as http_pool\n"
            "    http_pool.PoolManager().request('GET', 'https://example.invalid')\n",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Self-test test_normalize_count()" in error and "PoolManager" in error
            for error in errors
        ), errors)


    def test_bot1_rejects_imported_socket_factory_created_at_module_scope(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def test_normalize_count():\n",
            "from socket import socket as make_socket\n"
            "shared_socket = make_socket()\n"
            "def test_normalize_count():\n"
            "    shared_socket.connect(('example.invalid', 443))\n",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Self-test test_normalize_count()" in error and "shared_socket.connect" in error
            for error in errors
        ), errors)

    def test_bot1_rejects_urllib_opener_factory_created_at_module_scope(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def test_normalize_count():\n",
            "from urllib.request import build_opener as make_opener\n"
            "shared_opener = make_opener()\n"
            "def test_normalize_count():\n"
            "    shared_opener.open('https://example.invalid')\n",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Self-test test_normalize_count()" in error and "shared_opener.open" in error
            for error in errors
        ), errors)

    def test_bot1_rejects_network_callable_alias_inside_self_test_runner(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def run_self_tests():\n",
            "def run_self_tests():\n"
            "    from urllib.request import urlopen as fetch_url\n"
            "    fetch_url('https://example.invalid')\n",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("run_self_tests() не повинен" in error for error in errors), errors)

    def test_bot1_rejects_globals_reflection_inside_self_tests(self):
        cases = (
            ("def run_self_tests():\n", "    globals()\n"),
            ("def test_normalize_count():\n", "    globals()\n"),
        )
        for anchor, injected in cases:
            with self.subTest(anchor=anchor):
                files = self.valid_files()
                files["main.py"] = files["main.py"].replace(anchor, anchor + injected, 1)
                errors = validate_generated_project(files, require_discord=True)
                if anchor.startswith("def run_self_tests"):
                    self.assertTrue(any(
                        "run_self_tests() не повинен" in error for error in errors
                    ), errors)
                else:
                    self.assertTrue(any(
                        "Self-test test_normalize_count()" in error and "globals" in error
                        for error in errors
                    ), errors)




    def test_bot1_rejects_subscripted_and_reflective_builtin_import_inside_self_tests(self):
        cases = (
            ("def run_self_tests():\n", '    __builtins__["__import__"]("socket")\n'),
            ("def test_normalize_count():\n", '    __builtins__["__import__"]("socket")\n'),
            ("def test_normalize_count():\n", '    __builtins__.get("eval")("1 + 1")\n'),
            ("def test_normalize_count():\n", '    import builtins\n    builtins.__dict__.get("__import__")("socket")\n'),
        )
        for anchor, injected in cases:
            with self.subTest(anchor=anchor):
                files = self.valid_files()
                files["main.py"] = files["main.py"].replace(anchor, anchor + injected, 1)
                errors = validate_generated_project(files, require_discord=True)
                if anchor.startswith("def run_self_tests"):
                    self.assertTrue(any(
                        "run_self_tests() не повинен" in error for error in errors
                    ), errors)
                else:
                    self.assertTrue(any(
                        "Self-test test_normalize_count()" in error
                        and "dynamic __builtins__ lookup" in error
                        for error in errors
                    ), errors)

class AppCommandRegistrationValidationTests(unittest.TestCase):
    def test_module_level_app_commands_are_explicitly_registered(self):
        files = {
            "main.py": VALID_DISCORD_MAIN,
            "requirements.txt": "discord.py\naiohttp\n",
            "README.md": "# Test bot\n",
        }
        self.assertEqual(validate_generated_project(files, require_discord=True), [])

    def test_unregistered_module_level_app_command_is_rejected(self):
        source = VALID_DISCORD_MAIN.replace(
            "bot.tree.add_command(app_status_command)\n", "", 1
        )
        files = {
            "main.py": source,
            "requirements.txt": "discord.py\naiohttp\n",
            "README.md": "# Test bot\n",
        }
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "app_status_command()" in error and "реєстрації, яку цей validator може підтвердити" in error
            for error in errors
        ), errors)

    def test_registration_inside_uninvoked_helper_is_not_accepted(self):
        source = VALID_DISCORD_MAIN.replace(
            "bot.tree.add_command(app_status_command)\n", "", 1
        ) + "\ndef register_later():\n    bot.tree.add_command(app_status_command)\n"
        files = {
            "main.py": source,
            "requirements.txt": "discord.py\naiohttp\n",
            "README.md": "# Test bot\n",
        }
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "app_status_command()" in error and "реєстрації, яку цей validator може підтвердити" in error
            for error in errors
        ), errors)

    def test_registration_on_unrelated_command_tree_is_not_accepted(self):
        source = VALID_DISCORD_MAIN.replace(
            "bot.tree.add_command(app_status_command)",
            "other.tree.add_command(app_status_command)",
            1,
        )
        files = {
            "main.py": source,
            "requirements.txt": "discord.py\naiohttp\n",
            "README.md": "# Test bot\n",
        }
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "app_status_command()" in error
            and "реєстрації, яку цей validator може підтвердити" in error
            for error in errors
        ), errors)

    def test_slash_decorators_must_target_generated_bot(self):
        cases = (
            ('@bot.tree.command(name="count")', '@other.tree.command(name="count")'),
            ('@bot.hybrid_command(name="hybrid-status")', '@other.hybrid_command(name="hybrid-status")'),
        )
        for original, replacement in cases:
            with self.subTest(replacement=replacement):
                source = VALID_DISCORD_MAIN.replace(original, replacement, 1)
                files = {
                    "main.py": source,
                    "requirements.txt": "discord.py\naiohttp\n",
                    "README.md": "# Test bot\n",
                }
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "має бути зареєстрована саме на bot" in error
                    for error in errors
                ), errors)

    def test_app_commands_method_outside_cog_is_rejected(self):
        source = VALID_DISCORD_MAIN + """
class StatusContainer:
    @app_commands.command(name="status-container")
    async def status_container(self, interaction):
        await interaction.response.send_message("ready")
"""
        files = {
            "main.py": source,
            "requirements.txt": "discord.py\naiohttp\n",
            "README.md": "# Test bot\n",
        }
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "має бути методом класу commands.Cog або commands.GroupCog" in error
            for error in errors
        ), errors)

    def test_foreign_app_commands_namespace_is_rejected(self):
        module_source = VALID_DISCORD_MAIN.replace(
            "@app_commands.command(name=\"app-status\")",
            "@other.app_commands.command(name=\"app-status\")",
            1,
        )
        cog_source = VALID_DISCORD_MAIN.replace(
            "async def main():\n",
            "async def main():\n    await bot.add_cog(StatusCog(bot))\n",
            1,
        )
        cog_source = cog_source.replace(
            "async def main():\n",
            """class StatusCog(commands.Cog):
    @other.app_commands.command(name="foreign-cog-status")
    async def foreign_cog_status(self, interaction):
        await interaction.response.send_message("ready")

async def main():
""",
            1,
        )
        for source in (module_source, cog_source):
            with self.subTest(source=source[-300:]):
                files = {
                    "main.py": source,
                    "requirements.txt": "discord.py\naiohttp\n",
                    "README.md": "# Test bot\n",
                }
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any(
                    "використовує чужий" in error
                    and "app_commands namespace" in error
                    or "використовує чужий namespace" in error
                    for error in errors
                ), errors)

    def test_registered_app_commands_cog_method_is_accepted(self):
        source = VALID_DISCORD_MAIN.replace(
            "async def main():\n",
            "async def main():\n    await bot.add_cog(StatusCog(bot))\n",
            1,
        )
        cog_source = """
def cog_status_helper():
    return "cog-ready"

class StatusCog(commands.Cog):
    @app_commands.command(name="cog-status")
    async def cog_status(self, interaction):
        await interaction.response.send_message(cog_status_helper())

def test_cog_status_command():
    assert cog_status_helper() == "cog-ready"
"""
        source = source.replace(
            "async def main():\n",
            cog_source + "\nasync def main():\n",
            1,
        )
        source = source.replace(
            "    test_normalize_count()\n",
            "    test_normalize_count()\n    test_cog_status_command()\n",
            1,
        )
        files = {
            "main.py": source,
            "requirements.txt": "discord.py\naiohttp\n",
            "README.md": "# Test bot\n",
        }
        self.assertEqual(validate_generated_project(files, require_discord=True), [])

    def test_registered_discord_app_commands_group_cog_method_is_accepted(self):
        source = VALID_DISCORD_MAIN.replace(
            "async def main():\n",
            "async def main():\n    await bot.add_cog(StatusGroup(bot))\n",
            1,
        )
        cog_source = """
def group_cog_status_helper():
    return "group-cog-ready"

class StatusGroup(commands.GroupCog, name="status"):
    @discord.app_commands.command(name="group-cog-status")
    async def group_cog_status(self, interaction):
        await interaction.response.send_message(group_cog_status_helper())

def test_group_cog_status_command():
    assert group_cog_status_helper() == "group-cog-ready"
"""
        source = source.replace(
            "async def main():\n",
            cog_source + "\nasync def main():\n",
            1,
        )
        source = source.replace(
            "    test_normalize_count()\n",
            "    test_normalize_count()\n    test_group_cog_status_command()\n",
            1,
        )
        files = {
            "main.py": source,
            "requirements.txt": "discord.py\naiohttp\n",
            "README.md": "# Test bot\n",
        }
        self.assertEqual(validate_generated_project(files, require_discord=True), [])

    def test_unregistered_app_commands_cog_method_is_rejected(self):
        source = VALID_DISCORD_MAIN + """
class StatusCog(commands.Cog):
    @app_commands.command(name="cog-status")
    async def cog_status(self, interaction):
        await interaction.response.send_message("ready")
"""
        files = {
            "main.py": source,
            "requirements.txt": "discord.py\naiohttp\n",
            "README.md": "# Test bot\n",
        }
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "StatusCog.cog_status()" in error
            and "await bot.add_cog(StatusCog(...))" in error
            for error in errors
        ), errors)

    def test_cog_registration_inside_uninvoked_helper_is_not_accepted(self):
        source = VALID_DISCORD_MAIN + """
class StatusCog(commands.Cog):
    @app_commands.command(name="cog-status")
    async def cog_status(self, interaction):
        await interaction.response.send_message("ready")

async def register_cog_later():
    await bot.add_cog(StatusCog(bot))
"""
        files = {
            "main.py": source,
            "requirements.txt": "discord.py\naiohttp\n",
            "README.md": "# Test bot\n",
        }
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "StatusCog.cog_status()" in error
            and "await bot.add_cog(StatusCog(...))" in error
            for error in errors
        ), errors)

    def test_duplicate_cog_slash_handler_names_are_rejected(self):
        source = VALID_DISCORD_MAIN.replace(
            "async def main():\n",
            "async def main():\n"
            "    await bot.add_cog(StatusCog(bot))\n"
            "    await bot.add_cog(AdminCog(bot))\n",
            1,
        ) + """
class StatusCog(commands.Cog):
    @app_commands.command(name="status")
    async def status(self, interaction):
        await interaction.response.send_message("status")

class AdminCog(commands.Cog):
    @app_commands.command(name="admin-status")
    async def status(self, interaction):
        await interaction.response.send_message("admin")
"""
        files = {
            "main.py": source,
            "requirements.txt": "discord.py\naiohttp\n",
            "README.md": "# Test bot\n",
        }
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Slash-handler status() має неунікальне ім'я" in error
            for error in errors
        ), errors)


class GeneratedOrder1049FixtureTests(unittest.TestCase):
    def test_existing_order_1049_project_satisfies_current_generator_contract(self):
        fixture_root = Path(__file__).parent / "fixtures" / "order_1049"
        files = {
            "main.py": (fixture_root / "main.py").read_text(encoding="utf-8"),
            "requirements.txt": (fixture_root / "requirements.txt").read_text(encoding="utf-8"),
            "README.md": (fixture_root / "README.md").read_text(encoding="utf-8"),
        }
        self.assertEqual(validate_generated_project(files, require_discord=True), [])




if __name__ == "__main__":
    unittest.main()