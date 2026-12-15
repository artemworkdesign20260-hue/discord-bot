import ast
import io
import re
import tokenize
import unittest
from pathlib import Path


def load_validator():
    source = Path(__file__).resolve().parents[1].joinpath("main.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    helper = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_remove_python_comments"
    )
    function = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "validate_generated_project"
    )
    isolated = ast.Module(body=[helper, function], type_ignores=[])
    import sys
    namespace = {"ast": ast, "io": io, "re": re, "sys": sys, "tokenize": tokenize}
    exec(compile(isolated, "main.py", "exec"), namespace)
    return namespace["validate_generated_project"]


validate_generated_project = load_validator()


VALID_DISCORD_MAIN = '''
import os
import asyncio
import discord
from discord.ext import commands
from aiohttp import web

PORT = int(os.getenv("PORT", "10000"))
intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)
discord_ready = False
commands_synced = False
guild_sync_lock = asyncio.Lock()

async def sync_guild_commands(guild):
    bot.tree.copy_global_to(guild=guild)
    synced = await bot.tree.sync(guild=guild)
    return len(synced)

@bot.event
async def on_ready():
    global discord_ready, commands_synced
    async with guild_sync_lock:
        discord_ready = False
        commands_synced = False
        for guild in bot.guilds:
            await sync_guild_commands(guild)
        commands_synced = True
        discord_ready = True

@bot.event
async def on_resumed():
    global discord_ready
    async with guild_sync_lock:
        discord_ready = commands_synced

@bot.event
async def on_guild_join(guild):
    global discord_ready, commands_synced
    async with guild_sync_lock:
        discord_ready = False
        commands_synced = False
        await sync_guild_commands(guild)
        commands_synced = True
        discord_ready = True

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


if __name__ == "__main__":
    asyncio.run(main())
'''


class GeneratedProjectValidationTests(unittest.TestCase):
    def valid_files(self):
        return {
            "main.py": VALID_DISCORD_MAIN,
            "requirements.txt": "discord.py==2.7.1\naiohttp==3.14.5\n",
            "README.md": "# Discord bot\n\nEnvironment variables: DISCORD_TOKEN\n",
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
            "import os\n",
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
            "    print(message.content)\n"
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
        return files

    def test_accepts_minimal_wired_discord_project(self):
        self.assertEqual(validate_generated_project(self.valid_files(), require_discord=True), [])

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

    def test_accepts_pycryptodome_import_when_declared(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "import asyncio\n", "import asyncio\nfrom Crypto.Cipher import AES\n"
        )
        files["requirements.txt"] += "pycryptodome==3.23.0\n"
        self.assertEqual(validate_generated_project(files, require_discord=True), [])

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
        source = files["main.py"]
        start = source.index("@bot.event\nasync def on_resumed():")
        end = source.index("@bot.event\nasync def on_guild_join(guild):", start)
        files["main.py"] = source[:start] + source[end:]
        self.assertTrue(any("on_resumed()" in error or "guild_sync_lock" in error for error in validate_generated_project(files, require_discord=True)))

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
            'if __name__ == "__main__":' + chr(10) + '    asyncio.run(main())',
            'asyncio.run(main())',
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any('asyncio.run(main()) під if __name__' in error for error in errors))

    def test_rejects_direct_main_call_without_asyncio_entrypoint(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            'if __name__ == "__main__":' + chr(10) + '    asyncio.run(main())',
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

    def test_rejects_member_events_without_members_intent(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "async def main():",
            "@bot.event\nasync def on_member_join(member):\n    print(member.id)\n\nasync def main():",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("intents.members" in error for error in errors))

    def test_accepts_member_events_when_members_intent_is_enabled(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "intents = discord.Intents.default()",
            "intents = discord.Intents.default()\nintents.members = True",
        ).replace(
            "async def main():",
            "@bot.event\nasync def on_member_join(member):\n    print(member.id)\n\nasync def main():",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertFalse(any("intents.members" in error for error in errors))

    def test_rejects_presence_events_without_presences_intent(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "async def main():",
            "@bot.event\nasync def on_presence_update(before, after):\n    print(after.status)\n\nasync def main():",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("intents.presences" in error for error in errors))

    def test_accepts_presence_events_when_presences_intent_is_enabled(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "intents = discord.Intents.default()",
            "intents = discord.Intents.default()\nintents.presences = True",
        ).replace(
            "async def main():",
            "@bot.event\nasync def on_presence_update(before, after):\n    print(after.status)\n\nasync def main():",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertFalse(any("intents.presences" in error for error in errors))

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

    def test_rejects_protected_secret_read_through_os_module_alias(self):
        files = self.valid_files()
        files["helpers.py"] = (
            "import os\n"
            "runtime = os\n"
            "token = runtime.getenv('GITHUB_TOKEN')\n"
        )
        self.assertTrue(any(
            "захищену змінну GITHUB_TOKEN" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_os_process_function_assigned_to_alias(self):
        for source in (
            "import os\nrun_command = os.system\nrun_command('id')\n",
            "import os as runtime\nfirst = runtime.popen\nlaunch = first\nlaunch('id')\n",
            "import os\nruntime = os\nrun_command = runtime.system\nrun_command('id')\n",
        ):
            with self.subTest(source=source):
                files = self.valid_files()
                files["helpers.py"] = source
                self.assertTrue(any(
                    "імпортованої функції запуску процесів" in error
                    for error in validate_generated_project(files, require_discord=True)
                ))

    def test_rejects_builtin_code_execution_function_assigned_to_alias(self):
        for source in (
            "import builtins\nrun_code = builtins.exec\nrun_code('print(1)')\n",
            "import builtins as runtime\nfirst = runtime.eval\nsecond = first\nsecond('1 + 1')\n",
        ):
            with self.subTest(source=source):
                files = self.valid_files()
                files["helpers.py"] = source
                self.assertTrue(any(
                    "імпортованої функції виконання коду" in error
                    for error in validate_generated_project(files, require_discord=True)
                ))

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

    def test_rejects_sys_modules_dynamic_import_bypass(self):
        for source in (
            'import sys\nmodule = sys.modules["os"]\nvalue = module.environ.get("GITHUB_TOKEN")\n',
            'import sys as runtime\nmodule = runtime.modules["os"]\n',
            'from sys import modules as loaded\nmodule = loaded["os"]\n',
        ):
            with self.subTest(source=source):
                files = self.valid_files()
                files["helpers.py"] = source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any("sys.modules" in error for error in errors))

    def test_rejects_importlib_dynamic_module_loading(self):
        for source in (
            "import importlib\nimportlib.import_module('subprocess')\n",
            "from importlib import import_module as load\nload('subprocess')\n",
        ):
            with self.subTest(source=source):
                files = self.valid_files()
                files["helpers.py"] = source
                self.assertTrue(any("importlib" in error or "import_module" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_dangerous_os_and_builtins_access_through_getattr(self):
        for source in (
            "import os as runtime\ngetattr(runtime, 'system')('echo unsafe')\n",
            "import builtins as runtime\ngetattr(runtime, 'exec')('print(1)')\n",
            "import os as runtime\nname = 'system'\ngetattr(runtime, name)('echo unsafe')\n",
            "import os as runtime\nlookup = getattr\nlookup(runtime, 'system')('echo unsafe')\n",
            "import builtins as runtime\nfrom builtins import getattr as lookup\nlookup(runtime, 'exec')('print(1)')\n",
        ):
            with self.subTest(source=source):
                files = self.valid_files()
                files["helpers.py"] = source
                self.assertTrue(any("getattr" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_protected_environment_access_through_getattr(self):
        for source in (
            'import os\nlookup = getattr(os, "getenv")\ntoken = lookup("GITHUB_TOKEN")\n',
            'import os\nlookup = getattr(os.environ, "get")\ntoken = lookup("RENDER_API_KEY")\n',
            'import os\ntoken = getattr(os.environ, "get")("GITHUB_TOKEN")\n',
            'import os\nenv = os.environ\nlookup = getattr(env, "get")\ntoken = lookup("GITHUB_TOKEN")\n',
        ):
            with self.subTest(source=source):
                files = self.valid_files()
                files["helpers.py"] = source
                self.assertTrue(any(
                    "getattr" in error and "захищених змінних" in error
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

    def test_rejects_google_api_key_literal_in_any_generated_text_file(self):
        files = self.valid_files()
        files["config.json"] = '{"api_key":"AIza' + "A" * 35 + '"}'
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("config.json" in error and "схожий на секрет" in error for error in errors))

    def test_rejects_secret_access_through_environ_get_in_helper(self):
        files = self.valid_files()
        files["helpers.py"] = 'import os\nkey = os.environ.get("GITHUB_TOKEN")\n'
        self.assertTrue(any("GITHUB_TOKEN" in error and "helpers.py" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_protected_secret_reads_using_keyword_arguments(self):
        for expression in (
            'os.getenv(key="GITHUB_TOKEN")',
            'os.environ.get(key="RENDER_API_KEY")',
        ):
            with self.subTest(expression=expression):
                files = self.valid_files()
                files["helpers.py"] = "import os\nkey = " + expression + "\n"
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any("захищену змінну" in error for error in errors))

    def test_rejects_protected_secret_reads_through_environment_aliases(self):
        for source in (
            'import os\nenv = os.environ\nkey = env["GITHUB_TOKEN"]\n',
            'import os\nread_env = os.getenv\nkey = read_env("RENDER_API_KEY")\n',
            'import os\nfirst = os.environ\nsecond = first\nkey = second.get("GITHUB_TOKEN")\n',
        ):
            with self.subTest(source=source):
                files = self.valid_files()
                files["helpers.py"] = source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any("захищену змінну" in error for error in errors))

    def test_rejects_reads_of_grox_builder_credentials(self):
        protected_names = (
            "GROX_BUILDER_DISCORD_TOKEN",
            "BUILDER_DISCORD_TOKEN",
            "GROX_BUILDER_GROQ_API_KEY",
            "GROX_BUILDER_ZAI_API_KEY",
        )
        for name in protected_names:
            for expression in (
                f'os.getenv("{name}")',
                f'os.environ.get("{name}")',
                f'os.environ["{name}"]',
            ):
                with self.subTest(name=name, expression=expression):
                    files = self.valid_files()
                    files["helpers.py"] = "import os\nsecret = " + expression + "\n"
                    errors = validate_generated_project(files, require_discord=True)
                    self.assertTrue(
                        any("захищену змінну" in error and name in error for error in errors)
                    )

    def test_rejects_reads_of_grox_builder_credentials_through_aliases(self):
        for name in (
            "GROX_BUILDER_DISCORD_TOKEN",
            "BUILDER_DISCORD_TOKEN",
            "GROX_BUILDER_GROQ_API_KEY",
            "GROX_BUILDER_ZAI_API_KEY",
        ):
            source = (
                "import os\nenv = os.environ\n"
                f'secret = env["{name}"]\n'
            )
            with self.subTest(name=name):
                files = self.valid_files()
                files["helpers.py"] = source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(
                    any("захищену змінну" in error and name in error for error in errors)
                )

    def test_rejects_hardcoded_groq_key_pattern(self):
        files = self.valid_files()
        files["helpers.py"] = 'API_KEY = "gsk_ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890"\n'
        self.assertTrue(any("секрет" in error and "helpers.py" in error for error in validate_generated_project(files, require_discord=True)))

    def test_rejects_hardcoded_secret_in_env_file(self):
        files = self.valid_files()
        files[".env"] = "GROQ_API_KEY=gsk_ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890"
        self.assertTrue(any("секрет" in error and ".env" in error for error in validate_generated_project(files, require_discord=True)))


    def test_accepts_discord_token_read_through_environment_alias(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            'await bot.start(os.getenv("DISCORD_TOKEN"))',
            'env = os.environ\n    token = env["DISCORD_TOKEN"]\n    await bot.start(token)',
        )
        self.assertIn('env = os.environ', files["main.py"])
        self.assertIn('await bot.start(token)', files["main.py"])
        errors = validate_generated_project(files, require_discord=True)
        self.assertFalse(any("не читає токен із DISCORD_TOKEN" in error for error in errors))
        self.assertFalse(any("саме з DISCORD_TOKEN" in error for error in errors))

    def test_accepts_discord_token_read_with_keyword_argument(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            'await bot.start(os.getenv("DISCORD_TOKEN"))',
            'await bot.start(os.getenv(key="DISCORD_TOKEN"))',
        )
        self.assertIn('os.getenv(key="DISCORD_TOKEN")', files["main.py"])
        errors = validate_generated_project(files, require_discord=True)
        self.assertFalse(any("не читає токен із DISCORD_TOKEN" in error for error in errors))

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

    def test_rejects_missing_guild_join_sync(self):
        files = self.valid_files()
        source = files["main.py"]
        start = source.index("@bot.event\nasync def on_guild_join(guild):")
        end = source.index("@bot.event\nasync def on_disconnect():", start)
        files["main.py"] = source[:start] + source[end:]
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
            "        for guild in bot.guilds:",
            "        discord_ready = True" + chr(10) + "        for guild in bot.guilds:",
            1,
        )
        self.assertTrue(any(
            "on_ready()" in error or "commands_synced" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_guild_join_without_clearing_readiness_before_sync(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "        discord_ready = False" + chr(10)
            + "        commands_synced = False" + chr(10)
            + "        await sync_guild_commands(guild)",
            "        await sync_guild_commands(guild)",
        )
        self.assertTrue(any(
            "on_guild_join()" in error and "прапорці" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

    def test_rejects_guild_join_without_shared_lock(self):
        files = self.valid_files()
        source = files["main.py"]
        start = source.index("@bot.event\nasync def on_guild_join(guild):")
        end = source.index("@bot.event\nasync def on_disconnect():", start)
        join_handler = source[start:end].replace(
            "    async with guild_sync_lock:" + chr(10),
            "    if True:" + chr(10),
            1,
        )
        files["main.py"] = source[:start] + join_handler + source[end:]
        self.assertTrue(any(
            "on_guild_join()" in error and "lock" in error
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

    def test_rejects_clear_without_bot_manage_messages_permission(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def clear(interaction, count, bot_member):\n"
            "    if count < 1 or count > 100: return\n"
            "    if not interaction.user.guild_permissions.manage_messages: return\n"
            "    await interaction.channel.purge(limit=count, bulk=True)\n"
            "    if error.code == 50034: pass\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("право Manage Messages у бота" in error for error in errors))

    def test_rejects_unban_without_checking_existing_ban(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def unban(interaction, user):\n"
            "    await interaction.guild.unban(user)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/unban" in error and "fetch_ban" in error for error in errors))


    def test_rejects_unban_without_discord_id_format_validation(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def unban(interaction, user_id):\n"
            "    user = await interaction.guild.fetch_ban(int(user_id))\n"
            "    await interaction.guild.unban(user.user)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("довжину 17–20" in error for error in errors))

    def test_accepts_unban_with_discord_id_format_validation(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def unban(interaction, user_id, bot_member):\n"
            "    if not interaction.user.guild_permissions.ban_members: return\n"
            "    if not bot_member.guild_permissions.ban_members: return\n"
            "    if not user_id.isdigit() or not 17 <= len(user_id) <= 20: return\n"
            "    user = await interaction.guild.fetch_ban(int(user_id))\n"
            "    await interaction.guild.unban(user.user)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertFalse(any("/unban" in error for error in errors))

    def test_rejects_unban_without_actor_and_bot_permissions(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def unban(interaction, user_id):\n"
            "    if not user_id.isdigit() or not 17 <= len(user_id) <= 20: return\n"
            "    user = await interaction.guild.fetch_ban(int(user_id))\n"
            "    await interaction.guild.unban(user.user)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("Ban Members" in err for err in errors))

    def test_rejects_unban_checks_hidden_only_in_comments(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def unban(interaction, user_id):\n"
            "    # user_id.isdigit() and 17 <= len(user_id) <= 20\n"
            "    # await interaction.guild.fetch_ban(int(user_id))\n"
            "    await interaction.guild.unban(int(user_id))\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("fetch_ban" in error for error in errors))
        self.assertTrue(any("довжину 17–20" in error for error in errors))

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


    def test_rejects_renamed_kick_handler_without_moderation_guards(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def remove_member(interaction, member):\n"
            "    await member.kick()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /kick не має повного захисту (remove_member)" in error
            for error in errors
        ))

    def test_rejects_renamed_ban_handler_without_moderation_guards(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def remove_user(interaction, member):\n"
            "    await member.ban()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /ban не має повного захисту (remove_user)" in error
            for error in errors
        ))

    def test_rejects_kick_when_guards_exist_only_in_unrelated_nested_function(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def remove_member(interaction, member, bot_member):\n"
            "    async def unrelated_checks():\n"
            "        if not interaction.user.guild_permissions.kick_members: return\n"
            "        if not bot_member.guild_permissions.kick_members: return\n"
            "        if member.top_role >= bot_member.top_role: return\n"
            "        if member.top_role >= interaction.user.top_role: return\n"
            "        if member.id in (interaction.guild.owner_id, bot.user.id, interaction.user.id): return\n"
            "    await member.kick()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /kick не має повного захисту" in error
            for error in errors
        ))

    def test_accepts_nested_kick_helper_when_parent_checks_all_guards(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def remove_member(interaction, member, bot_member):\n"
            "    if not interaction.user.guild_permissions.kick_members: return\n"
            "    if not bot_member.guild_permissions.kick_members: return\n"
            "    if member.top_role >= bot_member.top_role: return\n"
            "    if member.top_role >= interaction.user.top_role: return\n"
            "    if member.id in (interaction.guild.owner_id, bot.user.id, interaction.user.id): return\n"
            "    async def perform_removal():\n"
            "        await member.kick()\n"
            "    await perform_removal()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertFalse(any("Команда /kick" in error for error in errors))

    def test_rejects_nested_kick_helper_when_parent_lacks_guards(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def remove_member(interaction, member):\n"
            "    async def perform_removal():\n"
            "        await member.kick()\n"
            "    await perform_removal()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("Команда /kick" in error for error in errors))

    def test_rejects_aliased_kick_method_without_moderation_guards(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def remove_member(interaction, member):\n"
            "    action = member.kick\n"
            "    await action()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/kick" in error for error in errors))

    def test_rejects_chained_kick_alias_without_moderation_guards(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def remove_member(interaction, member):\n"
            "    action = member.kick\n"
            "    callback = action\n"
            "    await callback()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/kick" in error for error in errors))

    def test_rejects_aliased_getattr_ban_without_moderation_guards(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def remove_user(interaction, member):\n"
            "    getter = getattr\n"
            "    action = getter(member, 'ban')\n"
            "    await action()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/ban" in error for error in errors))

    def test_rejects_methodcaller_kick_without_moderation_guards(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nimport operator\n"
            "async def remove_member(interaction, member):\n"
            "    kick_member = operator.methodcaller('kick')\n"
            "    kick_member(member)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/kick" in error for error in errors))

    def test_rejects_keyword_getattr_action_name_without_moderation_guards(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def remove_member(interaction, member):\n"
            "    action = getattr(member, name='kick')\n"
            "    await action()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/kick" in error for error in errors))

    def test_rejects_concatenated_getattr_action_name_without_guards(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def remove_member(interaction, member):\n"
            "    action = getattr(member, 'ki' + 'ck')\n"
            "    await action()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/kick" in error for error in errors))

    def test_rejects_concatenated_attrgetter_action_name_without_guards(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nimport operator\n"
            "async def remove_user(interaction, member):\n"
            "    action = operator.attrgetter('ba' + 'n')\n"
            "    await action(member)()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/ban" in error for error in errors))

    def test_rejects_imported_attrgetter_alias_without_moderation_guards(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nfrom operator import attrgetter as get_attr\n"
            "async def remove_member(interaction, member):\n"
            "    action = get_attr('kick')\n"
            "    await action(member)()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/kick" in error for error in errors))

    def test_rejects_operator_module_attrgetter_without_moderation_guards(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nimport operator as op\n"
            "async def remove_user(interaction, member):\n"
            "    action = op.attrgetter('ban')\n"
            "    await action(member)()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/ban" in error for error in errors))

    def test_rejects_imported_builtin_getattr_alias_without_moderation_guards(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nfrom builtins import getattr as read_attr\n"
            "async def remove_member(interaction, member):\n"
            "    action = read_attr(member, 'kick')\n"
            "    await action()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/kick" in error for error in errors))

    def test_rejects_builtins_module_getattr_alias_without_moderation_guards(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nimport builtins as bi\n"
            "async def remove_user(interaction, member):\n"
            "    action = bi.getattr(member, 'ban')\n"
            "    await action()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/ban" in error for error in errors))

    def test_rejects_aliased_partial_ban_without_moderation_guards(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nfrom functools import partial as bind\n"
            "async def remove_user(interaction, member):\n"
            "    action = bind(member.ban)\n"
            "    await action()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/ban" in error for error in errors))

    def test_rejects_aliased_methodcaller_kick_without_moderation_guards(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nfrom operator import methodcaller as invoke\n"
            "async def remove_member(interaction, member):\n"
            "    action = invoke('kick')\n"
            "    await action(member)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/kick" in error for error in errors))

    def test_rejects_partial_wrapped_kick_without_moderation_guards(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nfrom functools import partial\n"
            "async def remove_member(interaction, member):\n"
            "    action = partial(member.kick)\n"
            "    await action()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/kick" in error for error in errors))

    def test_rejects_dynamic_ban_method_without_moderation_guards(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def remove_user(interaction, member):\n"
            "    await getattr(member, 'ban')()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/ban" in error for error in errors))

    def test_rejects_renamed_clear_handler_without_guards(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def clean_history(interaction, count, bot_member):\n"
            "    await interaction.channel.purge(limit=count, bulk=True)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/clear" in error for error in errors))

    def test_rejects_renamed_unban_handler_without_guards(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def restore_user(interaction, user_id, bot_member):\n"
            "    await interaction.guild.unban(user_id)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("/unban" in error for error in errors))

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

    def test_rejects_ban_permission_guard_that_bans_before_return(self):
        files = self.valid_files()
        files["main.py"] += (
            "\\nasync def ban(interaction, member, guild, bot_member):\\n"
            "    if not interaction.user.guild_permissions.ban_members:\\n"
            "        await member.ban()\\n"
            "        return\\n"
            "    if not bot_member.guild_permissions.ban_members: return\\n"
            "    if member.top_role >= bot_member.top_role: return\\n"
            "    if interaction.user.id != guild.owner_id and member.top_role >= interaction.user.top_role: return\\n"
            "    if member.id in (guild.owner_id, bot_member.id, interaction.user.id): return\\n"
            "    await member.ban()\\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("повного захисту" in error for error in errors))

    def test_rejects_kick_permission_guard_that_kicks_before_return(self):
        files = self.valid_files()
        files["main.py"] += (
            "\\nasync def kick(interaction, member, guild, bot_member):\\n"
            "    if not interaction.user.guild_permissions.kick_members:\\n"
            "        await member.kick()\\n"
            "        return\\n"
            "    if not bot_member.guild_permissions.kick_members: return\\n"
            "    if member.top_role >= bot_member.top_role: return\\n"
            "    if interaction.user.id != guild.owner_id and member.top_role >= interaction.user.top_role: return\\n"
            "    if member.id in (guild.owner_id, bot_member.id, interaction.user.id): return\\n"
            "    await member.kick()\\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("повного захисту" in error for error in errors))

    def test_rejects_ban_without_separate_bot_permission_check(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def ban(interaction, member, guild, bot_member):\n"
            "    if not interaction.user.guild_permissions.ban_members: return\n"
            "    if member.top_role >= bot_member.top_role: return\n"
            "    if interaction.user.id != guild.owner_id and member.top_role >= interaction.user.top_role: return\n"
            "    if member.id in (guild.owner_id, bot_member.id, interaction.user.id): return\n"
            "    await member.ban()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("bot permission" in error for error in errors))

    def test_rejects_ban_without_role_and_self_protection(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def ban(interaction, member):\n"
            "    await member.ban()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("Команда /ban не має повного захисту" in error for error in errors))

    def test_rejects_slash_command_without_initial_interaction_response(self):
        files = self.valid_files()
        files["main.py"] += (
            "\n@bot.tree.command(name='hello')\n"
            "async def hello(interaction):\n"
            "    print('hello')\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "початкову відповідь" in error and "hello" in error
            for error in errors
        ))

    def test_rejects_slash_command_without_interaction_parameter(self):
        files = self.valid_files()
        files["main.py"] += (
            "\n@bot.tree.command(name='hello')\n"
            "async def hello():\n"
            "    pass\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "перший позиційний параметр" in error and "hello" in error
            for error in errors
        ))

    def test_rejects_slash_command_with_interaction_after_option(self):
        files = self.valid_files()
        files["main.py"] += (
            "\n@bot.tree.command(name='hello')\n"
            "async def hello(name: str, interaction):\n"
            "    await interaction.response.send_message('hello')\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "початкову відповідь" in error and "hello" in error
            for error in errors
        ))

    def test_rejects_keyword_only_interaction_parameter(self):
        files = self.valid_files()
        files["main.py"] += (
            "\n@bot.tree.command(name='hello')\n"
            "async def hello(*, interaction):\n"
            "    await interaction.response.send_message('hello')\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "перший позиційний параметр" in error and "hello" in error
            for error in errors
        ))

    def test_accepts_slash_command_with_nonstandard_interaction_name(self):
        files = self.valid_files()
        files["main.py"] += (
            "\n@bot.tree.command(name='hello')\n"
            "async def hello(ctx):\n"
            "    await ctx.response.send_message('hello')\n"
        )
        self.assertEqual(
            validate_generated_project(files, require_discord=True),
            [],
        )

    def test_detects_aliased_app_commands_module(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nfrom discord import app_commands as ac\n"
            "@ac.command(name='hello')\n"
            "async def hello(ctx):\n"
            "    pass\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "початкову відповідь" in error and "hello" in error
            for error in errors
        ))

    def test_detects_aliased_slash_command_decorator(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nfrom discord.app_commands import command as slash_command\n"
            "@slash_command(name='hello')\n"
            "async def hello(ctx):\n"
            "    pass\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "початкову відповідь" in error and "hello" in error
            for error in errors
        ))

    def test_rejects_response_hidden_in_nested_helper(self):
        files = self.valid_files()
        files["main.py"] += (
            "\n@bot.tree.command(name='hello')\n"
            "async def hello(interaction):\n"
            "    async def helper():\n"
            "        await interaction.response.send_message('hidden')\n"
            "    return None\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "початкову відповідь" in error and "hello" in error
            for error in errors
        ))

    def test_rejects_followup_hidden_in_nested_helper(self):
        files = self.valid_files()
        files["main.py"] += (
            "\n@bot.tree.command(name='long_task')\n"
            "async def long_task(interaction):\n"
            "    await interaction.response.defer()\n"
            "    async def helper():\n"
            "        await interaction.followup.send('hidden')\n"
            "    return None\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "followup.send()" in error and "long_task" in error
            for error in errors
        ))

    def test_accepts_slash_command_with_initial_response(self):
        files = self.valid_files()
        files["main.py"] += (
            "\n@bot.tree.command(name='hello')\n"
            "async def hello(interaction):\n"
            "    await interaction.response.send_message('hello')\n"
        )
        self.assertEqual(
            validate_generated_project(files, require_discord=True),
            [],
        )

    def test_rejects_slash_command_with_unanswered_dynamic_branch(self):
        files = self.valid_files()
        files["main.py"] += (
            "\n@bot.tree.command(name='conditional')\n"
            "async def conditional(interaction, allowed):\n"
            "    if allowed:\n"
            "        await interaction.response.send_message('yes')\n"
            "    else:\n"
            "        return\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "на кожному шляху" in error and "conditional" in error
            for error in errors
        ))

    def test_rejects_slash_response_hidden_in_short_circuit_expression(self):
        files = self.valid_files()
        files["main.py"] += (
            "\n@bot.tree.command(name='short_circuit')\n"
            "async def short_circuit(interaction, allowed):\n"
            "    allowed and await interaction.response.send_message('yes')\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "на кожному шляху" in error and "short_circuit" in error
            for error in errors
        ))

    def test_rejects_slash_response_hidden_in_conditional_expression(self):
        files = self.valid_files()
        files["main.py"] += (
            "\n@bot.tree.command(name='conditional_expr')\n"
            "async def conditional_expr(interaction, allowed):\n"
            "    await interaction.response.send_message('yes') if allowed else None\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "на кожному шляху" in error and "conditional_expr" in error
            for error in errors
        ))

    def test_accepts_slash_command_responding_in_both_dynamic_branches(self):
        files = self.valid_files()
        files["main.py"] += (
            "\n@bot.tree.command(name='conditional_ok')\n"
            "async def conditional_ok(interaction, allowed):\n"
            "    if allowed:\n"
            "        await interaction.response.send_message('yes')\n"
            "    else:\n"
            "        await interaction.response.send_message('no')\n"
        )
        self.assertEqual(
            validate_generated_project(files, require_discord=True),
            [],
        )

    def test_detects_qualified_discord_app_commands_decorator(self):
        files = self.valid_files()
        files["main.py"] += (
            "\n@discord.app_commands.command(name='hello')\n"
            "async def hello(interaction):\n"
            "    pass\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "початкову відповідь" in error and "hello" in error
            for error in errors
        ))

    def test_rejects_deferred_slash_command_without_followup(self):
        files = self.valid_files()
        files["main.py"] += (
            "\n@bot.tree.command(name='long_task')\n"
            "async def long_task(interaction):\n"
            "    await interaction.response.defer()\n"
            "    print('finished')\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "followup.send()" in error and "long_task" in error
            for error in errors
        ))

    def test_accepts_deferred_slash_command_with_followup(self):
        files = self.valid_files()
        files["main.py"] += (
            "\n@bot.tree.command(name='long_task')\n"
            "async def long_task(interaction):\n"
            "    await interaction.response.defer()\n"
            "    await interaction.followup.send('finished')\n"
        )
        self.assertEqual(
            validate_generated_project(files, require_discord=True),
            [],
        )


    def test_rejects_defer_when_followup_exists_only_on_other_branch(self):
        files = self.valid_files()
        files["main.py"] += (
            "\n@bot.tree.command(name='branch_defer')\n"
            "async def branch_defer(interaction, allowed):\n"
            "    if allowed:\n"
            "        await interaction.response.defer()\n"
            "    else:\n"
            "        await interaction.response.send_message('no')\n"
            "        await interaction.followup.send('not deferred')\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "шлях із defer()" in error and "branch_defer" in error
            for error in errors
        ))

    def test_accepts_defer_completed_with_edit_original_response(self):
        files = self.valid_files()
        files["main.py"] += (
            "\n@bot.tree.command(name='edit_deferred')\n"
            "async def edit_deferred(interaction):\n"
            "    await interaction.response.defer()\n"
            "    await interaction.edit_original_response(content='finished')\n"
        )
        self.assertEqual(
            validate_generated_project(files, require_discord=True),
            [],
        )

    def test_rejects_kick_guards_hidden_in_docstring(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def kick(interaction, member, guild, bot_member):\n"
            "    \"\"\"interaction.user.guild_permissions.kick_members "
            "bot_member.guild_permissions.kick_members "
            "member.top_role >= bot_member.top_role "
            "member.top_role >= interaction.user.top_role "
            "member.id in (guild.owner_id, bot_member.id, interaction.user.id) "
            "guild.owner_id bot.user.id interaction.user.id\"\"\"\n"
            "    await member.kick()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("Команда /kick не має повного захисту" in error for error in errors))

    def test_rejects_clear_guards_hidden_in_docstring(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def clear(interaction, count, bot_member):\n"
            "    \"\"\"count < 1 count > 100 manage_messages "
            "bot_member.guild_permissions.manage_messages bulk=True 50034\"\"\"\n"
            "    await interaction.channel.purge(limit=count, bulk=True)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("Команда /clear" in error for error in errors))

    def test_rejects_unban_guards_hidden_in_docstring(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def unban(interaction, user_id, bot_member):\n"
            "    \"\"\"interaction.user.guild_permissions.ban_members "
            "bot_member.guild_permissions.ban_members "
            "user_id.isdigit() 17 <= len(user_id) <= 20 fetch_ban\"\"\"\n"
            "    await interaction.guild.unban(int(user_id))\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("Ban Members" in error for error in errors))
        self.assertTrue(any("fetch_ban" in error for error in errors))
        self.assertTrue(any("довжину 17–20" in error for error in errors))

    def test_rejects_direct_url_git_and_local_path_dependencies(self):
        unsafe_requirements = (
            "danger-pkg @ https://example.invalid/danger.whl",
            "git+https://example.invalid/attacker/package.git",
            "file:///tmp/attacker.whl",
            "../local-package",
        )
        for requirement in unsafe_requirements:
            with self.subTest(requirement=requirement):
                files = self.valid_files()
                files["requirements.txt"] += requirement + "\n"
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any("URL, Git-залежність" in error for error in errors))

    def test_rejects_pip_index_and_install_options(self):
        for option in ("--index-url https://example.invalid/simple", "--extra-index-url https://example.invalid/simple", "-e git+https://example.invalid/package.git"):
            with self.subTest(option=option):
                files = self.valid_files()
                files["requirements.txt"] += option + "\n"
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any("pip-опцію" in error for error in errors))

    def test_accepts_normal_package_specifiers_and_environment_markers(self):
        files = self.valid_files()
        files["requirements.txt"] += "httpx>=0.27,<1; python_version >= '3.12'\n"
        self.assertEqual(validate_generated_project(files, require_discord=True), [])


    def test_rejects_getattr_moderation_action_via_module_string_constant(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nACTION_NAME = \"ki\" + \"ck\"\n"
            "async def renamed_handler(interaction, member):\n"
            "    action = getattr(member, ACTION_NAME)\n"
            "    await action()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /kick не має повного захисту" in error
            for error in errors
        ))

    def test_rejects_kick_when_guard_names_are_only_noop_expressions(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def renamed_handler(interaction, member, bot_member, bot):\n"
            "    interaction.user.guild_permissions.kick_members\n"
            "    bot_member.guild_permissions.kick_members\n"
            "    member.top_role >= bot_member.top_role\n"
            "    member.top_role >= interaction.user.top_role\n"
            "    member.id in (interaction.guild.owner_id, bot.user.id, interaction.user.id)\n"
            "    await member.kick()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /kick не має повного захисту" in error
            for error in errors
        ))

    def test_rejects_nonblocking_negated_permission_guards(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def renamed_handler(interaction, member, bot_member, bot):\n"
            "    if not interaction.user.guild_permissions.kick_members: pass\n"
            "    if not bot_member.guild_permissions.kick_members: pass\n"
            "    if member.top_role >= bot_member.top_role: return\n"
            "    if member.top_role >= interaction.user.top_role: return\n"
            "    if member.id in (interaction.guild.owner_id, bot.user.id, interaction.user.id): return\n"
            "    await member.kick()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /kick не має повного захисту" in error
            for error in errors
        ))

    def test_rejects_kick_when_permission_check_returns_for_authorized_user(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def renamed_handler(interaction, member, bot_member, bot):\n"
            "    if interaction.user.guild_permissions.kick_members: return\n"
            "    if bot_member.guild_permissions.kick_members: return\n"
            "    if member.top_role >= bot_member.top_role: return\n"
            "    if member.top_role >= interaction.user.top_role: return\n"
            "    if member.id in (interaction.guild.owner_id, bot.user.id, interaction.user.id): return\n"
            "    await member.kick()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /kick не має повного захисту" in error
            for error in errors
        ))

    def test_rejects_kick_when_permission_condition_does_not_block_action(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def renamed_handler(interaction, member, bot_member, bot):\n"
            "    if interaction.user.guild_permissions.kick_members: pass\n"
            "    if bot_member.guild_permissions.kick_members: pass\n"
            "    if member.top_role >= bot_member.top_role: pass\n"
            "    if member.top_role >= interaction.user.top_role: pass\n"
            "    if member.id in (interaction.guild.owner_id, bot.user.id, interaction.user.id): pass\n"
            "    await member.kick()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /kick не має повного захисту" in error
            for error in errors
        ))

    def test_rejects_weakened_role_hierarchy_guard(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def renamed_handler(interaction, member, bot_member, bot):\n"
            "    if not interaction.user.guild_permissions.kick_members: return\n"
            "    if not bot_member.guild_permissions.kick_members: return\n"
            "    if member.top_role >= bot_member.top_role and member.id == 123: return\n"
            "    if member.top_role >= interaction.user.top_role: return\n"
            "    if member.id in (interaction.guild.owner_id, bot.user.id, interaction.user.id): return\n"
            "    await member.kick()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /kick не має повного захисту" in error
            for error in errors
        ))

    def test_rejects_weakened_self_owner_protection_guard(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def renamed_handler(interaction, member, bot_member, bot):\n"
            "    if not interaction.user.guild_permissions.kick_members: return\n"
            "    if not bot_member.guild_permissions.kick_members: return\n"
            "    if member.top_role >= bot_member.top_role: return\n"
            "    if member.top_role >= interaction.user.top_role: return\n"
            "    if member.id in (interaction.guild.owner_id, bot.user.id, interaction.user.id) and member.id == 123: return\n"
            "    await member.kick()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /kick не має повного захисту" in error
            for error in errors
        ))

    def test_rejects_negated_permission_guard_weakened_by_and(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def renamed_handler(interaction, member, bot_member, bot):\n"
            "    if not interaction.user.guild_permissions.kick_members and False: return\n"
            "    if not bot_member.guild_permissions.kick_members: return\n"
            "    if member.top_role >= bot_member.top_role: return\n"
            "    if member.top_role >= interaction.user.top_role: return\n"
            "    if member.id in (interaction.guild.owner_id, bot.user.id, interaction.user.id): return\n"
            "    await member.kick()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /kick не має повного захисту" in error
            for error in errors
        ))


    def test_rejects_clear_impossible_combined_count_guard(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def renamed_clear(interaction, count, bot_member):\n"
            "    if count < 1 and count > 100: return\n"
            "    if not interaction.user.guild_permissions.manage_messages: return\n"
            "    if not bot_member.guild_permissions.manage_messages: return\n"
            "    await interaction.channel.purge(limit=count, bulk=False)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /clear" in error and "межі кількості" in error
            for error in errors
        ))

    def test_rejects_clear_permission_check_with_reversed_logic(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def renamed_clear(interaction, count, bot_member):\n"
            "    if count < 1 or count > 100: return\n"
            "    if interaction.user.guild_permissions.manage_messages: return\n"
            "    if not bot_member.guild_permissions.manage_messages: return\n"
            "    await interaction.channel.purge(limit=count, bulk=False)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /clear" in error and "викликувача" in error
            for error in errors
        ))

    def test_rejects_unban_permission_and_id_checks_with_reversed_logic(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def renamed_unban(interaction, user_id, bot_member):\n"
            "    if interaction.user.guild_permissions.ban_members: return\n"
            "    if bot_member.guild_permissions.ban_members: return\n"
            "    if user_id.isdigit() and 17 <= len(user_id) <= 20: return\n"
            "    user = await interaction.guild.fetch_ban(int(user_id))\n"
            "    await interaction.guild.unban(user.user)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("Ban Members" in error for error in errors))
        self.assertTrue(any("довжину 17–20" in error for error in errors))


    def test_rejects_unban_check_hidden_in_unreachable_branch(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def renamed_unban(interaction, user_id, bot_member):\n"
            "    if False:\n"
            "        await interaction.guild.fetch_ban(int(user_id))\n"
            "    if not interaction.user.guild_permissions.ban_members: return\n"
            "    if not bot_member.guild_permissions.ban_members: return\n"
            "    if not user_id.isdigit() or not 17 <= len(user_id) <= 20: return\n"
            "    await interaction.guild.unban(int(user_id))\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /unban" in error and "fetch_ban" in error
            for error in errors
        ))


    def test_rejects_clear_unrelated_50034_without_bulk_fallback(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def renamed_clear(interaction, count, bot_member):\n"
            "    if count < 1 or count > 100: return\n"
            "    if not interaction.user.guild_permissions.manage_messages: return\n"
            "    if not bot_member.guild_permissions.manage_messages: return\n"
            "    if 50034 == 50034: pass\n"
            "    await interaction.channel.purge(limit=count, bulk=True)\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("50034" in error for error in errors))

    def test_accepts_clear_real_50034_single_delete_fallback(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def renamed_clear(interaction, count, bot_member):\n"
            "    if count < 1 or count > 100: return\n"
            "    if not interaction.user.guild_permissions.manage_messages: return\n"
            "    if not bot_member.guild_permissions.manage_messages: return\n"
            "    try:\n"
            "        await interaction.channel.purge(limit=count, bulk=True)\n"
            "    except discord.HTTPException as error:\n"
            "        if error.code == 50034:\n"
            "            await interaction.channel.purge(limit=count, bulk=False)\n"
            "        else:\n"
            "            raise\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertFalse(any("50034" in error for error in errors))


    def test_rejects_slash_response_hidden_in_false_branch(self):
        files = self.valid_files()
        files["main.py"] += (
            "\n@bot.tree.command(name='hidden')\n"
            "async def hidden(interaction):\n"
            "    if False:\n"
            "        await interaction.response.send_message('never')\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "початкову відповідь" in error and "hidden" in error
            for error in errors
        ))

    def test_rejects_slash_response_after_unconditional_return(self):
        files = self.valid_files()
        files["main.py"] += (
            "\n@bot.tree.command(name='late')\n"
            "async def late(interaction):\n"
            "    return\n"
            "    await interaction.response.send_message('too late')\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "початкову відповідь" in error and "late" in error
            for error in errors
        ))

    def test_accepts_slash_response_in_return_expression(self):
        files = self.valid_files()
        files["main.py"] += (
            "\n@bot.tree.command(name='return_response')\n"
            "async def return_response(interaction):\n"
            "    return await interaction.response.send_message('hello')\n"
        )
        self.assertEqual(
            validate_generated_project(files, require_discord=True),
            [],
        )

    def test_rejects_unban_lookup_after_unconditional_return(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def renamed_unban(interaction, user_id, bot_member):\n"
            "    if not interaction.user.guild_permissions.ban_members: return\n"
            "    if not bot_member.guild_permissions.ban_members: return\n"
            "    if not user_id.isdigit() or not 17 <= len(user_id) <= 20: return\n"
            "    return\n"
            "    await interaction.guild.fetch_ban(int(user_id))\n"
            "    await interaction.guild.unban(int(user_id))\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "Команда /unban" in error and "fetch_ban" in error
            for error in errors
        ))


    def test_rejects_unban_when_fetch_ban_exception_is_swallowed(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def renamed_unban(interaction, user_id, bot_member):\n"
            "    if not interaction.user.guild_permissions.ban_members: return\n"
            "    if not bot_member.guild_permissions.ban_members: return\n"
            "    if not user_id.isdigit() or not 17 <= len(user_id) <= 20: return\n"
            "    try:\n"
            "        await interaction.guild.fetch_ban(int(user_id))\n"
            "    except discord.NotFound:\n"
            "        pass\n"
            "    await interaction.guild.unban(int(user_id))\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "придушення помилки" in error and "/unban" in error
            for error in errors
        ))

    def test_rejects_unban_action_before_ban_lookup(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def renamed_unban(interaction, user_id, bot_member):\n"
            "    if not interaction.user.guild_permissions.ban_members: return\n"
            "    if not bot_member.guild_permissions.ban_members: return\n"
            "    if not user_id.isdigit() or not 17 <= len(user_id) <= 20: return\n"
            "    await interaction.guild.unban(int(user_id))\n"
            "    await interaction.guild.fetch_ban(int(user_id))\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "перед unban()" in error and "/unban" in error
            for error in errors
        ))

    def test_rejects_unban_lookup_inside_conditional_branch(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def renamed_unban(interaction, user_id, bot_member):\n"
            "    if not interaction.user.guild_permissions.ban_members: return\n"
            "    if not bot_member.guild_permissions.ban_members: return\n"
            "    if not user_id.isdigit() or not 17 <= len(user_id) <= 20: return\n"
            "    if user_id:\n"
            "        await interaction.guild.fetch_ban(int(user_id))\n"
            "    await interaction.guild.unban(int(user_id))\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any(
            "придушення помилки" in error and "/unban" in error
            for error in errors
        ))

    def test_accepts_unban_with_lookup_before_action_and_uncaught_not_found(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def renamed_unban(interaction, user_id, bot_member):\n"
            "    if not interaction.user.guild_permissions.ban_members: return\n"
            "    if not bot_member.guild_permissions.ban_members: return\n"
            "    if not user_id.isdigit() or not 17 <= len(user_id) <= 20: return\n"
            "    ban_entry = await interaction.guild.fetch_ban(int(user_id))\n"
            "    await interaction.guild.unban(ban_entry.user)\n"
        )
        self.assertFalse(any(
            "/unban" in error
            for error in validate_generated_project(files, require_discord=True)
        ))

if __name__ == "__main__":
    unittest.main()
