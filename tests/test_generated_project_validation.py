import ast
import re
import unittest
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
from aiohttp import web

PORT = int(os.getenv("PORT", "10000"))
intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)
discord_ready = False
commands_synced = False

async def sync_guild_commands(guild):
    bot.tree.copy_global_to(guild=guild)
    synced = await bot.tree.sync(guild=guild)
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

def bot_status_label():
    return "ready"

def test_bot_status_label():
    assert bot_status_label() == "ready"

def run_self_tests():
    test_bot_status_label()

async def main():
    await start_health_server()
    await bot.start(os.getenv("DISCORD_TOKEN"))


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        run_self_tests()
        raise SystemExit(0)
    else:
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
            "import os\nimport sys\nimport uuid\nimport " + database_driver + "\n",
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
            "\nimport hashlib\nimport unicodedata\n"
            "\nBOT2_MIN_GUILD_MEMBERS = 500\n"
            'PROJECT_TYPE = "Discord bot"\n'
            'MODERATOR_APPROVAL = "moderator approval"\n'
            'EUROPE_PRIORITY = "European"\n'
            'DEDUPLICATION = "duplicate"\n'
            'DATABASE_URL = os.getenv("DATABASE_URL")\n'
            "@bot.event\n"
            "async def on_message(message):\n"
            "    if not meets_minimum_member_filter(message.guild.member_count):\n"
            "        return\n"
            "    await persist_message_and_checkpoint(message)\n"
            "    print(message.content)\n"
            "@bot.tree.command(name='approve_lead')\n"
            "async def approve_lead(interaction):\n"
            "    if not is_authorized_moderator(\n"
            "        interaction.user.id,\n"
            "        [role.id for role in interaction.user.roles],\n"
            "        MODERATOR_USER_IDS,\n"
            "        MODERATOR_ROLE_IDS,\n"
            "        interaction.user.guild_permissions.administrator,\n"
            "    ):\n"
            "        return\n"
            "    await persist_review_decision(interaction)\n"
            "    return True\n"
        )
        extra += (
            "MODERATOR_USER_IDS = set()\n"
            "MODERATOR_ROLE_IDS = set()\n"
            "def classify_lead(text):\n"
            "    return 'discord bot' in text.casefold()\n"
            "def is_duplicate_lead_key(lead_key, existing_keys):\n"
            "    return lead_key in existing_keys\n"
            "def build_dedupe_key(text):\n"
            "    normalized = unicodedata.normalize('NFKC', ' '.join(text.split()).casefold())\n"
            "    return hashlib.sha256(normalized.encode('utf-8')).hexdigest()\n"
            "async def is_duplicate_lead_in_database(dedupe_key, db_pool=None):\n"
            "    database = db_pool if db_pool is not None else pool\n"
            "    return await database.fetchval('SELECT EXISTS(SELECT 1 FROM leads WHERE dedupe_key = $1)', dedupe_key)\n"
            "def meets_minimum_member_filter(member_count, minimum=None):\n"
            "    return member_count >= (minimum or BOT2_MIN_GUILD_MEMBERS)\n"
            "def is_authorized_moderator(user_id, role_ids, moderator_user_ids, moderator_role_ids, is_guild_admin=False):\n"
            "    return is_guild_admin or user_id in moderator_user_ids or bool(set(role_ids) & set(moderator_role_ids))\n"
            "def test_lead_classification():\n"
            "    assert classify_lead('discord bot request')\n"
            "    assert not classify_lead('unrelated chat')\n"
            "class FakeDedupePool:\n"
            "    async def fetchval(self, query, key):\n"
            "        return key == 'known'\n"
            "def test_deduplication():\n"
            "    fake_pool = FakeDedupePool()\n"
            "    assert is_duplicate_lead_key('lead-1', {'lead-1'})\n"
            "    assert not is_duplicate_lead_key('lead-2', {'lead-1'})\n"
            "    assert build_dedupe_key('  Discord BOT  request  ') == build_dedupe_key('discord bot request')\n"
            "def test_minimum_member_filter():\n"
            "    assert meets_minimum_member_filter(500)\n"
            "    assert not meets_minimum_member_filter(499)\n"
            "def test_moderator_authorization():\n"
            "    assert is_authorized_moderator(1, [], {1}, set())\n"
            "    assert not is_authorized_moderator(2, [], {1}, set())\n"
            "async def run_self_tests():\n"
            "    test_bot_status_label()\n"
            "    test_lead_classification()\n"
            "    test_deduplication()\n"
            "    test_minimum_member_filter()\n"
            "    test_moderator_authorization()\n"
        )
        files["main.py"] = files["main.py"].replace(
            'if __name__ == "__main__":\n    asyncio.run(main())',
            'if __name__ == "__main__":\n'
            '    if "--self-test" in sys.argv:\n'
            '        asyncio.run(run_self_tests())\n'
            '        raise SystemExit(0)\n'
            '    else:\n'
            '        asyncio.run(main())',
        )
        if database_driver == "asyncpg":
            extra += (
                "async def connect_database():\n"
                "    pool = await asyncpg.create_pool(DATABASE_URL)\n"
                "    async with pool.acquire() as connection:\n"
                "        await connection.execute('CREATE TABLE IF NOT EXISTS leads (lead_id TEXT PRIMARY KEY, dedupe_key TEXT NOT NULL UNIQUE, status TEXT NOT NULL, review_decision TEXT, reviewed_by TEXT)')\n"
                "        await connection.execute('CREATE TABLE IF NOT EXISTS processing_checkpoints (event_key TEXT PRIMARY KEY, guild_id BIGINT NOT NULL, channel_id BIGINT NOT NULL, message_id BIGINT NOT NULL, content TEXT NOT NULL, state TEXT NOT NULL, lease_owner TEXT, lease_until TIMESTAMPTZ)')\n"
                "    return pool\n"
            )
            extra += (
                "async def persist_message_and_checkpoint(message):\n"
                "    async with pool.acquire() as connection:\n"
                "        async with connection.transaction():\n"
                ""
                "            await connection.execute(\"INSERT INTO processing_checkpoints (event_key, guild_id, channel_id, message_id, content, state, lease_owner, lease_until) VALUES ($1, $2, $3, $4, $5, 'pending', NULL, NULL) ON CONFLICT DO NOTHING\", str(message.id), message.guild.id, message.channel.id, message.id, message.content)\n"
                "    await process_checkpoint({'event_key': str(message.id), 'guild_id': message.guild.id, 'channel_id': message.channel.id, 'message_id': message.id, 'content': message.content})\n"
                "async def persist_review_decision(interaction):\n"
                "    await pool.execute('UPDATE leads SET status = $1, review_decision = $2, reviewed_by = $3 WHERE lead_id = $4', 'reviewed', 'approved', str(interaction.user.id), 'fixture')\n"
                "async def recover_incomplete_checkpoints():\n"
                "    pending = await pool.fetch(\"SELECT event_key, guild_id, channel_id, message_id, content FROM processing_checkpoints WHERE state = 'pending' OR (state = 'processing' AND (lease_until IS NULL OR lease_until <= clock_timestamp()))\")\n"
                "    if pending:\n"
                "        for checkpoint in pending:\n"
                "            await process_checkpoint(checkpoint)\n"
                "async def renew_checkpoint_lease(event_key, worker_id, lease_lost):\n"
                "    while True:\n"
                "        await asyncio.sleep(30)\n"
                "        try:\n"
                "            renewed = await pool.fetchrow(\"UPDATE processing_checkpoints SET lease_until = clock_timestamp() + INTERVAL '2 minutes' WHERE event_key = $1 AND state = 'processing' AND lease_owner = $2 AND lease_until > clock_timestamp() RETURNING event_key\", event_key, worker_id)\n"
                "        except Exception:\n"
                "            lease_lost.set()\n"
                "            return\n"
                "        if renewed is None:\n"
                "            lease_lost.set()\n"
                "            return\n"
                "async def process_checkpoint(checkpoint):\n"
                "    worker_id = uuid.uuid4().hex\n"
                "    claim = await pool.fetchrow(\"UPDATE processing_checkpoints SET state = 'processing', lease_owner = $2, lease_until = clock_timestamp() + INTERVAL '2 minutes' WHERE event_key = $1 AND state IN ('pending', 'processing') AND (lease_until IS NULL OR lease_until < clock_timestamp()) RETURNING event_key\", checkpoint['event_key'], worker_id)\n"
                "    if claim is None:\n"
                "        return None\n"
                "    lease_lost = asyncio.Event()\n"
                "    heartbeat = asyncio.create_task(renew_checkpoint_lease(checkpoint['event_key'], worker_id, lease_lost))\n"
                "    try:\n"
                "        classified = classify_lead(checkpoint['content'])\n"
                "        dedupe_key = build_dedupe_key(checkpoint['content'])\n"
                "        duplicate = await is_duplicate_lead_in_database(dedupe_key)\n"
                "        if lease_lost.is_set():\n"
                "            raise RuntimeError('checkpoint lease lost')\n"
                "        async with pool.acquire() as connection:\n"
                "            async with connection.transaction():\n"
                "                if lease_lost.is_set():\n"
                "                    raise RuntimeError('checkpoint lease lost')\n"
                "                if classified and not duplicate:\n"
                "                    await connection.execute(\"INSERT INTO leads (lead_id, dedupe_key, status) SELECT $1, $2, $3 WHERE EXISTS (SELECT 1 FROM processing_checkpoints WHERE event_key = $1 AND state = 'processing' AND lease_owner = $4 AND lease_until > clock_timestamp()) ON CONFLICT DO NOTHING\", checkpoint['event_key'], dedupe_key, 'new', worker_id)\n"
                "                completed = await connection.fetchrow(\"UPDATE processing_checkpoints SET state = 'processed' WHERE event_key = $1 AND state = 'processing' AND lease_owner = $2 AND lease_until > clock_timestamp() RETURNING event_key\", checkpoint['event_key'], worker_id)\n"
                "                if completed is None:\n"
                "                    raise RuntimeError('checkpoint lease lost before commit')\n"
                "        return checkpoint\n"
                "    finally:\n"
                "        heartbeat.cancel()\n"
                "        try:\n"
                "            await heartbeat\n"
                "        except asyncio.CancelledError:\n"
                "            pass\n"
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
        if database_driver == "asyncpg":
            files["main.py"] = files["main.py"].replace(
                "async def main():\n",
                "async def main():\n    global pool\n    pool = await connect_database()\n    await recover_incomplete_checkpoints()\n    recovery_task = asyncio.create_task(recover_checkpoint_loop())\n",
            )
            files["main.py"] = files["main.py"].replace(
                '    await bot.start(os.getenv("DISCORD_TOKEN"))',
                '    try:\n'
                '        await bot.start(os.getenv("DISCORD_TOKEN"))\n'
                '    finally:\n'
                '        recovery_task.cancel()\n'
                '        try:\n'
                '            await recovery_task\n'
                '        except asyncio.CancelledError:\n'
                '            pass',
                1,
            )
            files["main.py"] = files["main.py"].replace(
                'if __name__ == "__main__":',
                "async def recover_checkpoint_loop():\n"
                "    while True:\n"
                "        await asyncio.sleep(30)\n"
                "        try:\n"
                "            await recover_incomplete_checkpoints()\n"
                "        except Exception:\n"
                "            logger.exception('checkpoint recovery sweep failed')\n\n"
                'if __name__ == "__main__":',
                1,
            )
        return files

    def test_bot2_rejects_recovery_task_without_shutdown_cancellation(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "        recovery_task.cancel()\n",
            "",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("скасовувати recovery_task і await-ити її у finally" in error for error in errors))

    def test_bot2_rejects_recovery_task_without_shutdown_await(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "            await recovery_task\n",
            "            pass # await removed\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("скасовувати recovery_task і await-ити її у finally" in error for error in errors))

    def test_bot2_rejects_recovery_task_without_cancelled_error_handling(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "            await recovery_task\n        except asyncio.CancelledError:",
            "            await recovery_task\n        except RuntimeError:",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("скасовувати recovery_task і await-ити її у finally" in error for error in errors))

    def test_bot2_rejects_recovery_delay_only_on_error_path(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "async def recover_checkpoint_loop():\n"
            "    while True:\n"
            "        await asyncio.sleep(30)\n",
            "async def recover_checkpoint_loop():\n"
            "    while True:\n",
            1,
        ).replace(
            "        except Exception:\n"
            "            logger.exception('checkpoint recovery sweep failed')\n",
            "        except Exception:\n"
            "            await asyncio.sleep(30)\n"
            "            logger.exception('checkpoint recovery sweep failed')\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("фоновий recovery loop" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_recovery_loop_with_unsafe_sleep_interval(self):
        for delay in ("0", "3600"):
            with self.subTest(delay=delay):
                files = self.bot2_files("asyncpg")
                files["main.py"] = files["main.py"].replace(
                    "async def recover_checkpoint_loop():\n"
                    "    while True:\n"
                    "        await asyncio.sleep(30)",
                    "async def recover_checkpoint_loop():\n"
                    "    while True:\n"
                    f"        await asyncio.sleep({delay})",
                    1,
                )
                errors = validate_generated_project(files, bot2=True, require_discord=True)
                self.assertTrue(
                    any("фоновий recovery loop" in error for error in errors),
                    msg=repr(errors),
                )

    def test_bot2_rejects_recovery_loop_without_sweep_error_handling(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "async def recover_checkpoint_loop():\n"
            "    while True:\n"
            "        await asyncio.sleep(30)\n"
            "        try:\n"
            "            await recover_incomplete_checkpoints()\n"
            "        except Exception:\n"
            "            logger.exception('checkpoint recovery sweep failed')\n",
            "async def recover_checkpoint_loop():\n"
            "    while True:\n"
            "        await asyncio.sleep(30)\n"
            "        await recover_incomplete_checkpoints()\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("перехоплювати Exception навколо кожного recovery sweep" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_recovery_sweep_handler_that_exits_retry_loop(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "        except Exception:\n"
            "            logger.exception('checkpoint recovery sweep failed')\n",
            "        except Exception:\n"
            "            logger.exception('checkpoint recovery sweep failed')\n"
            "            return\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("перехоплювати Exception навколо кожного recovery sweep" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_nested_return_in_recovery_sweep_handler(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "            logger.exception('checkpoint recovery sweep failed')",
            "            if should_stop:\n"
            "                return\n"
            "            logger.exception('checkpoint recovery sweep failed')",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("перехоплювати Exception навколо кожного recovery sweep" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_unrelated_exception_handler_for_recovery_sweep(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "        try:\n"
            "            await recover_incomplete_checkpoints()\n"
            "        except Exception:\n"
            "            logger.exception('checkpoint recovery sweep failed')\n",
            "        try:\n"
            "            await asyncio.sleep(0)\n"
            "        except Exception:\n"
            "            logger.exception('unrelated operation failed')\n"
            "        await recover_incomplete_checkpoints()\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("перехоплювати Exception навколо кожного recovery sweep" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_requires_background_retry_for_live_checkpoint_leases(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "async def recover_checkpoint_loop():\n"
            "    while True:\n"
            "        await asyncio.sleep(30)\n"
            "        try:\n"
            "            await recover_incomplete_checkpoints()\n"
            "        except Exception:\n"
            "            logger.exception('checkpoint recovery sweep failed')\n",
            "",
        ).replace(
            "    recovery_task = asyncio.create_task(recover_checkpoint_loop())\n",
            "",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("фоновий recovery loop" in error for error in errors))

    def test_rejects_regular_discord_bot_without_self_tests(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def test_bot_status_label():\n    assert bot_status_label() == \"ready\"\n\n",
            "",
        ).replace("def run_self_tests():\n    test_bot_status_label()\n\n", "")
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("test_* самотест" in error for error in errors))

    def test_rejects_trivial_constant_self_test(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            'assert bot_status_label() == "ready"',
            "assert True",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("змістовні" in error or "константу" in error for error in errors))

    def test_rejects_runner_that_hides_a_test_in_a_conditional(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "def run_self_tests():\n    test_bot_status_label()",
            "def run_self_tests():\n    if False:\n        test_bot_status_label()",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("run_self_tests()" in error for error in errors))

    def test_rejects_self_test_branch_that_does_not_exit(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "        raise SystemExit(0)\n",
            "",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("завершувати процес" in error for error in errors))

    def test_rejects_self_test_branch_after_gateway_start(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            '    if "--self-test" in sys.argv:\n'
            '        run_self_tests()\n'
            '        raise SystemExit(0)\n'
            '    else:\n'
            '        asyncio.run(main())',
            '    asyncio.run(main())\n'
            '    if "--self-test" in sys.argv:\n'
            '        run_self_tests()\n'
            '        raise SystemExit(0)',
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("ПЕРШОЮ дією" in error for error in errors))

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


    def test_bot2_rejects_discarded_database_pool_and_accepts_global_assignment(self):
        files = self.bot2_files("asyncpg")
        message = "connect_database() не може повертати pool, який main() просто відкидає"
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertFalse(any(message in error for error in errors), msg=repr(errors))

        files["main.py"] = files["main.py"].replace(
            "async def main():\n"
            "    global pool\n"
            "    pool = await connect_database()\n",
            "async def main():\n"
            "    await connect_database()\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any(message in error for error in errors), msg=repr(errors))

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

    def test_bot2_rejects_self_tests_without_negative_cases(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    assert not classify_lead('unrelated chat')\n",
            "",
        ).replace(
            "    assert not is_duplicate_lead_key('lead-2', {'lead-1'})\n",
            "",
        ).replace(
            "    assert not meets_minimum_member_filter(499)\n",
            "",
        ).replace(
            "    assert not is_authorized_moderator(2, [], {1}, set())\n",
            "",
        )
        errors = validate_generated_project(
            files,
            bot2=True,
            require_discord=True,
        )
        self.assertGreaterEqual(
            sum("позитивний, і негативний випадок" in error for error in errors),
            4,
        )

    def test_bot2_nested_same_name_function_does_not_shadow_recovery_helper(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] += (
            "\ndef unrelated_wrapper():\n"
            "    async def recover_incomplete_checkpoints():\n"
            "        return None\n"
            "    async def process_checkpoint(checkpoint):\n"
            "        return None\n"
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertFalse(any("recover_incomplete_checkpoints" in error for error in errors))
        self.assertFalse(any("process_checkpoint" in error for error in errors))

    def test_bot2_rejects_unawaited_startup_recovery(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    await recover_incomplete_checkpoints()\n",
            "    recover_incomplete_checkpoints()\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("await-ити recover_incomplete_checkpoints()" in error for error in errors))

    def test_bot2_rejects_recovery_started_after_discord_gateway(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    await recover_incomplete_checkpoints()\n",
            "",
            1,
        ).replace(
            '        await bot.start(os.getenv("DISCORD_TOKEN"))\n',
            '        await bot.start(os.getenv("DISCORD_TOKEN"))\n'
            "        await recover_incomplete_checkpoints()\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("до bot.start()" in error for error in errors))

    def test_bot2_rejects_recovery_helper_not_called_from_startup(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    await recover_incomplete_checkpoints()\n",
            "",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("main() має викликати recover_incomplete_checkpoints()" in error for error in errors), msg=repr(errors))

    def test_bot2_rejects_missing_checkpoint_processor_function(self):
        files = self.bot2_files("asyncpg")
        lines = files["main.py"].splitlines(keepends=True)
        start = next(i for i, line in enumerate(lines) if line.startswith("async def process_checkpoint("))
        end = next(i for i in range(start + 1, len(lines)) if lines[i].startswith("async def ") or lines[i].startswith("def "))
        del lines[start:end]
        files["main.py"] = "".join(lines)
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("має реалізувати process_checkpoint(checkpoint)" in error for error in errors))

    def test_bot2_rejects_recovery_that_does_not_replay_each_checkpoint(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "            await process_checkpoint(checkpoint)\n",
            "            pass\n",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("повторно обробляти кожну незавершену подію" in error for error in errors))

    def test_bot2_rejects_new_checkpoint_marked_processed_immediately(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "VALUES ($1, $2, $3, $4, $5, 'pending', NULL, NULL)",
            "VALUES ($1, $2, $3, $4, $5, 'processed', NULL, NULL)",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("незавершеному стані pending/processing" in error for error in errors))

    def test_bot2_rejects_checkpoint_completion_before_classification(self):
        files = self.bot2_files("asyncpg")
        lines = files["main.py"].splitlines(keepends=True)
        classification_index = next(
            i for i, line in enumerate(lines)
            if "classified = classify_lead(" in line
        )
        lines.pop(classification_index)
        completion_index = next(
            i for i, line in enumerate(lines)
            if "UPDATE processing_checkpoints SET state = 'processed'" in line
        )
        lines.insert(
            completion_index + 1,
            "                classified = classify_lead(checkpoint['content'])" + chr(10),
        )
        files["main.py"] = "".join(lines)
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("реально класифікувати подію" in error for error in errors))

    def test_bot2_rejects_checkpoint_processor_without_atomic_lease_claim(self):
        files = self.bot2_files("asyncpg")
        lines = files["main.py"].splitlines(keepends=True)
        claim_index = next(
            i for i, line in enumerate(lines)
            if "claim = await pool.fetchrow(" in line
            and "UPDATE processing_checkpoints" in line
        )
        lines.pop(claim_index)
        files["main.py"] = "".join(lines)
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("атомарно захоплювати" in error for error in errors))

    def test_bot2_rejects_checkpoint_claim_without_parenthesized_lease_guard(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "AND (lease_until IS NULL OR lease_until < clock_timestamp())",
            "AND lease_until IS NULL OR lease_until < clock_timestamp()",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("має атомарно захоплювати pending або прострочену processing-контрольну точку" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_checkpoint_claim_with_tautological_lease_guard(self):
        for bypass in ("OR TRUE", "OR 1 = 1", "OR 'x' = 'x'", "OR 2 > 1"):
            with self.subTest(bypass=bypass):
                files = self.bot2_files("asyncpg")
                files["main.py"] = files["main.py"].replace(
                    "(lease_until IS NULL OR lease_until < clock_timestamp())",
                    f"(lease_until IS NULL OR lease_until < clock_timestamp() {bypass})",
                    1,
                )
                errors = validate_generated_project(files, bot2=True, require_discord=True)
                self.assertTrue(
                    any("має атомарно захоплювати pending або прострочену processing-контрольну точку" in error for error in errors),
                    msg=repr(errors),
                )

    def test_bot2_rejects_checkpoint_processor_that_ignores_failed_claim(self):
        files = self.bot2_files("asyncpg")
        lines = files["main.py"].splitlines(keepends=True)
        guard_index = next(i for i, line in enumerate(lines) if line.strip() == "if claim is None:")
        del lines[guard_index:guard_index + 2]
        files["main.py"] = "".join(lines)
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("захоплення повернуло None" in error for error in errors))

    def test_bot2_rejects_heartbeat_task_not_awaited_during_cleanup(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "await heartbeat",
            "pass  # heartbeat task is not awaited",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("очікувати завершення" in error for error in errors))

    def test_bot2_rejects_heartbeat_exception_handler_that_only_defines_nested_signal(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "        except Exception:\n"
            "            lease_lost.set()\n"
            "            return\n",
            "        except Exception:\n"
            "            def unused_signal():\n"
            "                lease_lost.set()\n"
            "            return\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("періодичне поновлення lease" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_renewal_loss_check_that_only_defines_nested_signal(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "        if renewed is None:\n"
            "            lease_lost.set()\n"
            "            return\n",
            "        if renewed is None:\n"
            "            def unused_signal():\n"
            "                lease_lost.set()\n"
            "            return\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("періодичне поновлення lease" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_heartbeat_exception_signal_in_unreachable_branch(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "        except Exception:\n"
            "            lease_lost.set()\n"
            "            return\n",
            "        except Exception:\n"
            "            if False:\n"
            "                lease_lost.set()\n"
            "            return\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("періодичне поновлення lease" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_heartbeat_with_wrong_event_key_sql_argument(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "RETURNING event_key\", event_key, worker_id)",
            "RETURNING event_key\", worker_id, worker_id)",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("періодичне поновлення lease" in error for error in errors))

    def test_bot2_rejects_heartbeat_with_wrong_owner_sql_argument(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "RETURNING event_key\", event_key, worker_id)",
            "RETURNING event_key\", event_key, event_key)",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("періодичне поновлення lease" in error for error in errors))

    def test_bot2_rejects_heartbeat_started_for_wrong_checkpoint(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "renew_checkpoint_lease(checkpoint['event_key'], worker_id, lease_lost)",
            "renew_checkpoint_lease(checkpoint['message_id'], worker_id, lease_lost)",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("періодичне поновлення lease" in error for error in errors))

    def test_bot2_rejects_unawaited_heartbeat_renewal(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "renewed = await pool.fetchrow(\"UPDATE processing_checkpoints",
            "renewed = pool.fetchrow(\"UPDATE processing_checkpoints",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("періодичне поновлення lease" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_unawaited_heartbeat_sleep(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "        await asyncio.sleep(30)\n",
            "        asyncio.sleep(30)\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("періодичне поновлення lease" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_heartbeat_delay_only_on_error_path(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "        await asyncio.sleep(30)\n",
            "",
            1,
        ).replace(
            "        except Exception:\n"
            "            lease_lost.set()\n"
            "            return\n",
            "        except Exception:\n"
            "            lease_lost.set()\n"
            "            await asyncio.sleep(30)\n"
            "            return\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("періодичне поновлення lease" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_heartbeat_interval_that_can_outlive_lease(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "async def renew_checkpoint_lease(event_key, worker_id, lease_lost):\n"
            "    while True:\n"
            "        await asyncio.sleep(30)",
            "async def renew_checkpoint_lease(event_key, worker_id, lease_lost):\n"
            "    while True:\n"
            "        await asyncio.sleep(180)",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("періодичне поновлення lease" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_heartbeat_without_extending_lease_in_set_clause(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "SET lease_until = clock_timestamp() + INTERVAL '2 minutes'",
            "SET state = 'processing'",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("періодичне поновлення lease" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_heartbeat_that_does_not_return_updated_row(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            " AND lease_until > clock_timestamp() RETURNING event_key",
            " AND lease_until > clock_timestamp()",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("періодичне поновлення lease" in error for error in errors))

    def test_bot2_rejects_checkpoint_processor_without_lease_heartbeat(self):
        files = self.bot2_files("asyncpg")
        source = files["main.py"]
        heartbeat_start = source.index("async def renew_checkpoint_lease(")
        processor_start = source.index("async def process_checkpoint(", heartbeat_start)
        files["main.py"] = (
            source[:heartbeat_start]
            + "async def renew_checkpoint_lease(event_key, worker_id, lease_lost):\n    return None\n"
            + source[processor_start:]
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("періодичне поновлення lease" in error for error in errors))

    def test_bot2_rejects_shared_static_checkpoint_worker_identity(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "worker_id = uuid.uuid4().hex",
            "worker_id = 'worker-1'",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("унікальний worker_id" in error for error in errors))

    def test_bot2_rejects_checkpoint_claim_lease_guard_hidden_in_sql_comment(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "(lease_until IS NULL OR lease_until < clock_timestamp())",
            "/* lease_until IS NULL OR lease_until < clock_timestamp() */ TRUE",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("атомарно захоплювати" in error for error in errors), msg=repr(errors))

    def test_bot2_rejects_checkpoint_completion_fence_hidden_in_sql_comment(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "state = 'processed' WHERE event_key = $1 AND state = 'processing' AND lease_owner = $2 AND lease_until > clock_timestamp() RETURNING event_key",
            "state = 'processed' WHERE event_key = $1 AND state = 'processing' AND lease_owner = $2 /* AND lease_until > clock_timestamp() */ TRUE RETURNING event_key",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("чинного lease" in error or "одній транзакції" in error or "clock_timestamp()" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_checkpoint_claim_without_assigning_new_owner(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "lease_owner = $2, ",
            "",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("атомарно захоплювати" in error for error in errors))

    def test_bot2_rejects_checkpoint_claim_without_extending_lease(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            ", lease_until = clock_timestamp() + INTERVAL '2 minutes'",
            "",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("атомарно захоплювати" in error for error in errors))

    def test_bot2_rejects_unawaited_lead_insert_inside_transaction(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "await connection.execute(\"INSERT INTO leads",
            "connection.execute(\"INSERT INTO leads",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("одній транзакції" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_lead_insert_on_connection_outside_transaction(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "await connection.execute(\"INSERT INTO leads",
            "await pool.execute(\"INSERT INTO leads",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("одній транзакції" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_lead_insert_hidden_in_dead_transaction_branch(self):
        files = self.bot2_files("asyncpg")
        lines = files["main.py"].splitlines(keepends=True)
        index = next(i for i, line in enumerate(lines) if "INSERT INTO leads" in line)
        lines[index] = "                    if False:" + chr(10) + "    " + lines[index]
        files["main.py"] = "".join(lines)
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("одній транзакції" in error or "реальне збереження лідів" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_checkpoint_completion_not_atomic_with_lead(self):
        files = self.bot2_files("asyncpg")
        lines = files["main.py"].splitlines(keepends=True)
        lines = [
            line.replace("async with connection.transaction():", "if True:")
            if "async with connection.transaction():" in line else line
            for line in lines
        ]
        files["main.py"] = "".join(lines)
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("одній транзакції" in error for error in errors))

    def test_bot2_rejects_checkpoint_claim_with_wrong_event_identity(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "RETURNING event_key\", checkpoint['event_key'], worker_id)",
            "RETURNING event_key\", checkpoint['message_id'], worker_id)",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("checkpoint['event_key']" in error for error in errors))

    def test_bot2_rejects_lead_insert_with_wrong_event_identity(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "checkpoint['event_key'], dedupe_key, 'new', worker_id)",
            "checkpoint['message_id'], dedupe_key, 'new', worker_id)",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("одній транзакції" in error for error in errors))

    def test_bot2_rejects_checkpoint_completion_with_wrong_event_identity(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "UPDATE processing_checkpoints SET state = 'processed' WHERE event_key = $1 AND state = 'processing' AND lease_owner = $2 AND lease_until > clock_timestamp() RETURNING event_key\", checkpoint['event_key'], worker_id)",
            "UPDATE processing_checkpoints SET state = 'processed' WHERE event_key = $1 AND state = 'processing' AND lease_owner = $2 AND lease_until > clock_timestamp() RETURNING event_key\", checkpoint['message_id'], worker_id)",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("checkpoint['event_key']" in error for error in errors))
    def test_bot2_rejects_lead_insert_with_wrong_lease_owner_parameter(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "lease_owner = $4 AND lease_until > clock_timestamp()) ON CONFLICT DO NOTHING",
            "lease_owner = $3 AND lease_until > clock_timestamp()) ON CONFLICT DO NOTHING",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("одній транзакції" in error for error in errors))

    def test_bot2_rejects_lead_insert_without_live_lease_guard(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            " WHERE EXISTS (SELECT 1 FROM processing_checkpoints WHERE event_key = $1 AND state = 'processing' AND lease_owner = $4 AND lease_until > clock_timestamp())",
            "",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("одній транзакції" in error for error in errors))

    def test_bot2_rejects_checkpoint_completion_without_live_lease_fence(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "UPDATE processing_checkpoints SET state = 'processed' WHERE event_key = $1 AND state = 'processing' AND lease_owner = $2 AND lease_until > clock_timestamp() RETURNING event_key",
            "UPDATE processing_checkpoints SET state = 'processed' WHERE event_key = $1 AND state = 'processing' AND lease_owner = $2 RETURNING event_key",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("чинного lease" in error or "clock_timestamp()" in error for error in errors))

    def test_bot2_rejects_checkpoint_completion_with_different_lease_parameter(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "UPDATE processing_checkpoints SET state = 'processed' WHERE event_key = $1 AND state = 'processing' AND lease_owner = $2 AND lease_until > clock_timestamp() RETURNING event_key",
            "UPDATE processing_checkpoints SET state = 'processed' WHERE event_key = $1 AND state = 'processing' AND lease_owner = $3 AND lease_until > clock_timestamp() RETURNING event_key",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("той самий параметр lease_owner" in error for error in errors))

    def test_bot2_rejects_heartbeat_lease_fence_hidden_in_sql_comment(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "AND lease_until > clock_timestamp() RETURNING event_key",
            "/* AND lease_until > clock_timestamp() */ TRUE RETURNING event_key",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("renew_checkpoint_lease" in error for error in errors), msg=repr(errors))

    def test_bot2_rejects_heartbeat_that_renews_an_expired_lease(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            " AND lease_until > clock_timestamp() RETURNING event_key",
            " RETURNING event_key",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("періодичне поновлення lease" in error for error in errors))

    def test_bot2_rejects_checkpoint_processor_that_skips_classification_and_deduplication(self):
        files = self.bot2_files("asyncpg")
        lines = files["main.py"].splitlines(keepends=True)
        lines = [
            line for line in lines
            if "classified = classify_lead(" not in line
            and "duplicate = is_duplicate_lead_in_database(" not in line
        ]
        files["main.py"] = "".join(lines)
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("реально класифікувати подію" in error for error in errors))

    def test_bot2_rejects_checkpoint_processor_that_does_not_mark_completion(self):
        files = self.bot2_files("asyncpg")
        lines = files["main.py"].splitlines(keepends=True)
        lines = [
            line for line in lines
            if "UPDATE processing_checkpoints SET state = 'processed'" not in line
        ]
        files["main.py"] = "".join(lines)
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("позначати контрольну точку як processed/completed" in error for error in errors))

    def test_bot2_rejects_checkpoint_completion_update_without_event_identity(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "UPDATE processing_checkpoints SET state = 'processed' WHERE event_key = $1",
            "UPDATE processing_checkpoints SET state = 'processed' WHERE TRUE",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("позначати контрольну точку як processed/completed" in error for error in errors))

    def test_bot2_rejects_missing_startup_recovery_for_incomplete_checkpoints(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    await recover_incomplete_checkpoints()\n",
            "",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any(
            "main() має await-ити recover_incomplete_checkpoints()" in error
            or "main() має викликати recover_incomplete_checkpoints()" in error
            for error in errors
        ), msg=repr(errors))

    def test_bot2_rejects_checkpoint_schema_without_recoverable_payload(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "processing_checkpoints (event_key TEXT PRIMARY KEY, guild_id BIGINT NOT NULL, channel_id BIGINT NOT NULL, message_id BIGINT NOT NULL, content TEXT NOT NULL, state TEXT NOT NULL",
            "processing_checkpoints (event_key TEXT PRIMARY KEY, state TEXT NOT NULL",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("вміст події" in error for error in errors))

    def test_bot2_rejects_recovery_query_that_drops_event_payload(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "SELECT event_key, guild_id, channel_id, message_id, content FROM processing_checkpoints",
            "SELECT event_key, guild_id, channel_id, message_id FROM processing_checkpoints",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("вміст події" in error for error in errors))

    def test_bot2_rejects_checkpoint_insert_with_static_payload(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "message.id, message.content)",
            "message.id, 'placeholder')",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("реальний вміст події" in error for error in errors))

    def test_bot2_rejects_payload_passed_only_as_unused_sql_argument(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "message.id, message.content)",
            "message.id, 'placeholder', message.content)",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("реальний вміст події" in error for error in errors))

    def test_bot2_rejects_checkpoint_without_discord_message_identity(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "message.guild.id",
            "0",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("guild_id/channel_id/message_id" in error for error in errors))

    def test_bot2_rejects_checkpoint_insert_that_drops_event_payload(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "processing_checkpoints (event_key, guild_id, channel_id, message_id, content, state, lease_owner, lease_until)",
            "processing_checkpoints (event_key, guild_id, channel_id, message_id, state, lease_owner, lease_until)",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("вміст події" in error for error in errors))

    def test_bot2_rejects_deduplication_without_database_lookup(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "return await database.fetchval('SELECT EXISTS(SELECT 1 FROM leads WHERE dedupe_key = $1)', dedupe_key)",
            "return False",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("нормалізований хеш вмісту" in error for error in errors))

    def test_bot2_rejects_leads_without_unique_dedupe_key(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "dedupe_key TEXT NOT NULL UNIQUE",
            "dedupe_key TEXT NOT NULL",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("нормалізований хеш вмісту" in error for error in errors))

    def test_bot2_rejects_non_awaited_database_deduplication(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "duplicate = await is_duplicate_lead_in_database(dedupe_key)",
            "duplicate = is_duplicate_lead_in_database(dedupe_key)",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("нормалізований хеш вмісту" in error for error in errors))

    def test_bot2_rejects_database_lookup_that_ignores_dedupe_key_parameter(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "return await database.fetchval('SELECT EXISTS(SELECT 1 FROM leads WHERE dedupe_key = $1)', dedupe_key)",
            "return await database.fetchval('SELECT EXISTS(SELECT 1 FROM leads WHERE dedupe_key = $1)', event_key)",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("нормалізований хеш вмісту" in error for error in errors))

    def test_bot2_rejects_dedupe_key_derived_from_discord_event_id(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "dedupe_key = build_dedupe_key(checkpoint['content'])",
            "dedupe_key = build_dedupe_key(checkpoint['event_key'])",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("нормалізований хеш вмісту" in error for error in errors))

    def test_bot2_rejects_dedupe_key_overwritten_with_discord_event_id(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "dedupe_key = build_dedupe_key(checkpoint['content'])\n        duplicate = await is_duplicate_lead_in_database(dedupe_key)",
            "dedupe_key = build_dedupe_key(checkpoint['content'])\n        dedupe_key = checkpoint['event_key']\n        duplicate = await is_duplicate_lead_in_database(dedupe_key)",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("нормалізований хеш вмісту" in error for error in errors))

    def test_bot2_rejects_database_lookup_with_discord_event_id(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "duplicate = await is_duplicate_lead_in_database(dedupe_key)",
            "duplicate = await is_duplicate_lead_in_database(checkpoint['event_key'])",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("нормалізований хеш вмісту" in error for error in errors))

    def test_bot2_rejects_database_deduplication_after_lead_insert(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "        duplicate = await is_duplicate_lead_in_database(dedupe_key)\n",
            "",
            1,
        ).replace(
            "                completed = await connection.fetchrow(",
            "                duplicate = await is_duplicate_lead_in_database(dedupe_key)\n"
            "                completed = await connection.fetchrow(",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("нормалізований хеш вмісту" in error for error in errors))

    def test_bot2_rejects_lead_insert_with_event_id_as_dedupe_key(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "checkpoint['event_key'], dedupe_key, 'new', worker_id",
            "checkpoint['event_key'], checkpoint['event_key'], 'new', worker_id",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("нормалізований хеш вмісту" in error for error in errors))

    def test_bot2_rejects_dedupe_builder_without_nfkc_normalization(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "unicodedata.normalize('NFKC', ' '.join(text.split()).casefold())",
            "' '.join(text.split()).casefold()",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("нормалізований хеш вмісту" in error for error in errors))

    def test_bot2_rejects_reassigned_normalized_dedupe_input(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    return hashlib.sha256(normalized.encode('utf-8')).hexdigest()",
            "    normalized = 'attacker-controlled-value'\n"
            "    return hashlib.sha256(normalized.encode('utf-8')).hexdigest()",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("нормалізований хеш вмісту" in error for error in errors))

    def test_bot2_rejects_database_dedupe_lookup_in_dead_branch(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "        duplicate = await is_duplicate_lead_in_database(dedupe_key)\n",
            "        if False:\n"
            "            duplicate = await is_duplicate_lead_in_database(dedupe_key)\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("нормалізований хеш вмісту" in error for error in errors))

    def test_bot2_rejects_dedupe_lookup_in_constant_false_comparison(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "        duplicate = await is_duplicate_lead_in_database(dedupe_key)\n",
            "        if 1 == 2:\n"
            "            duplicate = await is_duplicate_lead_in_database(dedupe_key)\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("нормалізований хеш вмісту" in error for error in errors))

    def test_bot2_rejects_dedupe_lookup_in_dead_conditional_expression(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "        duplicate = await is_duplicate_lead_in_database(dedupe_key)\n",
            "        duplicate = await is_duplicate_lead_in_database(dedupe_key) if False else False\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("нормалізований хеш вмісту" in error for error in errors))

    def test_bot2_rejects_dedupe_lookup_after_empty_iteration(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "        duplicate = await is_duplicate_lead_in_database(dedupe_key)\n",
            "        for _ in ():\n"
            "            duplicate = await is_duplicate_lead_in_database(dedupe_key)\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("нормалізований хеш вмісту" in error for error in errors))

    def test_bot2_rejects_dedupe_lookup_after_unconditional_return(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "        duplicate = await is_duplicate_lead_in_database(dedupe_key)\n",
            "        return None\n"
            "        duplicate = await is_duplicate_lead_in_database(dedupe_key)\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("нормалізований хеш вмісту" in error for error in errors))

    def test_bot2_rejects_database_connection_without_persistent_writes(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    await persist_message_and_checkpoint(message)\n",
            "",
        ).replace(
            "    await persist_review_decision(interaction)\n",
            "",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("INSERT INTO leads" in error for error in errors))
        self.assertTrue(any("processing_checkpoints" in error for error in errors))
        self.assertTrue(any("review_decision" in error for error in errors))

    def test_bot2_rejects_unreachable_postgres_schema_initialization(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    pool = await connect_database()\n",
            "    pool = await asyncpg.create_pool(DATABASE_URL)\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("схему PostgreSQL" in error for error in errors))

    def test_bot2_rejects_lead_persistence_not_called_from_message_handler(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    await persist_message_and_checkpoint(message)\n",
            "",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("INSERT INTO leads" in error for error in errors))

    def test_bot2_rejects_checkpoint_write_not_called_from_message_handler(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    await persist_message_and_checkpoint(message)\n",
            "",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("processing_checkpoints" in error for error in errors))

    def test_bot2_rejects_review_write_not_called_from_moderator_command(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    await persist_review_decision(interaction)\n",
            "",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("review_decision" in error for error in errors))

    def test_bot2_rejects_nontransactional_lead_checkpoint_writes(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "        async with connection.transaction():\n",
            "        if True:\n",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("транзакції" in error for error in errors))

    def test_bot2_rejects_non_idempotent_lead_and_checkpoint_inserts(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            " ON CONFLICT DO NOTHING",
            "",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("ON CONFLICT" in error for error in errors))

    def test_bot2_accepts_postgres_dsn_keyword(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "asyncpg.create_pool(DATABASE_URL)",
            "asyncpg.create_pool(dsn=DATABASE_URL)",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertFalse(any("відкривати з'єднання PostgreSQL" in error for error in errors))

    def test_bot2_rejects_nested_return_authorization_bypass(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "        return\n"
            "    await persist_review_decision(interaction)\n"
            "    return True\n",
            "        def nested_helper():\n"
            "            return\n"
            "        perform_sensitive_action()\n"
            "    return True\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("Проблемні команди: approve_lead" in error for error in errors))

    def test_bot2_rejects_sensitive_action_before_authorization_return(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "        return\n"
            "    await persist_review_decision(interaction)\n"
            "    return True\n",
            "        perform_sensitive_action()\n"
            "        return\n"
            "    await persist_review_decision(interaction)\n"
            "    return True\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("Проблемні команди: approve_lead" in error for error in errors))

    def test_bot2_rejects_self_test_with_wrong_positive_polarity(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    assert classify_lead('discord bot request')\n",
            "    assert not classify_lead('discord bot request')\n",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("позитивний, і негативний випадок" in error for error in errors))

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
            "def test_lead_classification():\n"
            "    assert classify_lead('discord bot request')\n"
            "    assert not classify_lead('unrelated chat')\n",
            "def test_lead_classification():\n    pass\n",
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

    def test_bot2_rejects_policy_helpers_not_used_by_runtime(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    if not meets_minimum_member_filter(message.guild.member_count):\n"
            "        return\n",
            "",
        )
        command_block = (
            "@bot.tree.command(name='approve_lead')\n"
            "async def approve_lead(interaction):\n"
            "    if not is_authorized_moderator(\n"
            "        interaction.user.id,\n"
            "        [role.id for role in interaction.user.roles],\n"
            "        MODERATOR_USER_IDS,\n"
            "        MODERATOR_ROLE_IDS,\n"
            "        interaction.user.guild_permissions.administrator,\n"
            "    ):\n"
            "        return\n"
            "    await persist_review_decision(interaction)\n"
            "    return True\n"
        )
        files["main.py"] = files["main.py"].replace(command_block, "")
        errors = validate_generated_project(
            files,
            bot2=True,
            require_discord=True,
        )
        self.assertTrue(any("зареєстрованому on_message()" in error for error in errors))
        self.assertTrue(any("slash-команда модерації" in error for error in errors))

    def test_bot2_rejects_member_filter_called_only_outside_message_handler(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    if not meets_minimum_member_filter(message.guild.member_count):\n"
            "        return\n",
            "",
        )
        files["main.py"] += (
            "\ndef unrelated_helper():\n"
            "    return meets_minimum_member_filter(500)\n"
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("зареєстрованому on_message()" in error for error in errors))

    def test_bot2_rejects_member_filter_without_real_guild_member_count(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "meets_minimum_member_filter(message.guild.member_count)",
            "meets_minimum_member_filter(500)",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("зареєстрованому on_message()" in error for error in errors))

    def test_bot2_rejects_moderator_authorization_only_in_message_handler(self):
        files = self.bot2_files("asyncpg")
        command_block = (
            "@bot.tree.command(name='approve_lead')\n"
            "async def approve_lead(interaction):\n"
            "    if not is_authorized_moderator(\n"
            "        interaction.user.id,\n"
            "        [role.id for role in interaction.user.roles],\n"
            "        MODERATOR_USER_IDS,\n"
            "        MODERATOR_ROLE_IDS,\n"
            "        interaction.user.guild_permissions.administrator,\n"
            "    ):\n"
            "        return\n"
            "    await persist_review_decision(interaction)\n"
            "    return True\n"
        )
        files["main.py"] = files["main.py"].replace(
            command_block,
            "",
        ).replace(
            "    print(message.content)\n",
            "    if not is_authorized_moderator(message.author.id, [], set(), set(), False):\n"
            "        return\n"
            "    print(message.content)\n",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("slash-команда модерації" in error for error in errors))

    def test_bot2_rejects_moderator_command_with_wrong_actor_identity(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "interaction.user.id,",
            "message.author.id,",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("interaction.user.id" in error for error in errors))

    def test_bot2_rejects_moderator_command_without_real_admin_permission(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "interaction.user.guild_permissions.administrator,",
            "False,",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("guild_permissions.administrator" in error for error in errors))

    def test_bot2_rejects_member_filter_result_that_is_not_a_guard(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    if not meets_minimum_member_filter(message.guild.member_count):\n"
            "        return\n",
            "    meets_minimum_member_filter(message.guild.member_count)\n",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("зареєстрованому on_message()" in error for error in errors))

    def test_bot2_rejects_moderator_authorization_result_that_is_not_a_guard(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    if not is_authorized_moderator(\n"
            "        interaction.user.id,\n"
            "        [role.id for role in interaction.user.roles],\n"
            "        MODERATOR_USER_IDS,\n"
            "        MODERATOR_ROLE_IDS,\n"
            "        interaction.user.guild_permissions.administrator,\n"
            "    ):\n"
            "        return\n",
            "    authorized = is_authorized_moderator(\n"
            "        interaction.user.id,\n"
            "        [role.id for role in interaction.user.roles],\n"
            "        MODERATOR_USER_IDS,\n"
            "        MODERATOR_ROLE_IDS,\n"
            "        interaction.user.guild_permissions.administrator,\n"
            "    )\n",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("slash-команда модерації" in error for error in errors))

    def test_bot2_rejects_raw_moderator_roles_without_role_ids(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "[role.id for role in interaction.user.roles]",
            "[role for role in interaction.user.roles]",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("interaction.user.roles" in error for error in errors))

    def test_bot2_rejects_inverted_member_filter_guard(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "if not meets_minimum_member_filter(message.guild.member_count):",
            "if meets_minimum_member_filter(message.guild.member_count):",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("зареєстрованому on_message()" in error for error in errors))

    def test_bot2_rejects_member_filter_with_only_nested_return(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    if not meets_minimum_member_filter(message.guild.member_count):\n"
            "        return\n",
            "    if not meets_minimum_member_filter(message.guild.member_count):\n"
            "        if message.author.bot:\n"
            "            return\n",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("зареєстрованому on_message()" in error for error in errors))

    def test_bot2_rejects_authorization_guard_hidden_in_uninvoked_nested_function(self):
        files = self.bot2_files("asyncpg")
        original = (
            "    if not is_authorized_moderator(\n"
            "        interaction.user.id,\n"
            "        [role.id for role in interaction.user.roles],\n"
            "        MODERATOR_USER_IDS,\n"
            "        MODERATOR_ROLE_IDS,\n"
            "        interaction.user.guild_permissions.administrator,\n"
            "    ):\n"
            "        return\n"
        )
        hidden = (
            "    async def hidden_guard():\n"
            "        if not is_authorized_moderator(\n"
            "            interaction.user.id,\n"
            "            [role.id for role in interaction.user.roles],\n"
            "            MODERATOR_USER_IDS,\n"
            "            MODERATOR_ROLE_IDS,\n"
            "            interaction.user.guild_permissions.administrator,\n"
            "        ):\n"
            "            return\n"
        )
        self.assertIn(original, files["main.py"])
        files["main.py"] = files["main.py"].replace(original, hidden, 1)
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("slash-команда модерації" in error for error in errors))

    def test_bot2_rejects_moderator_guard_with_only_nested_return(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    ):\n"
            "        return\n"
            "    await persist_review_decision(interaction)\n"
            "    return True\n",
            "    ):\n"
            "        if interaction.user.bot:\n"
            "            return\n"
            "    return True\n",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("slash-команда модерації" in error for error in errors))

    def test_bot2_rejects_prefix_command_as_moderator_slash_command(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "@bot.tree.command(name='approve_lead')",
            "@bot.command(name='approve_lead')",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("slash-команда модерації" in error for error in errors))

    def test_bot2_nested_same_name_helper_cannot_shadow_unsafe_kick_command(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] += (
            "\n@bot.tree.command(name='kick')\n"
            "async def kick(interaction, member):\n"
            "    await member.kick()\n"
            "\ndef unrelated_wrapper():\n"
            "    async def kick(interaction, member):\n"
            "        if interaction.user.guild_permissions.kick_members:\n"
            "            await member.kick()\n"
            "    return kick\n"
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("Команда /kick не має повного захисту" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_cog_kick_method_is_included_in_moderation_validation(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] += (
            "\nclass ModerationCog:\n"
            "    @app_commands.command(name='kick')\n"
            "    async def kick(self, interaction, member):\n"
            "        await member.kick()\n"
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("Команда /kick не має повного захисту" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_unban_nested_helper_cannot_supply_ban_existence_check(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] += (
            "\n@bot.tree.command(name='unban')\n"
            "async def unban(interaction, user):\n"
            "    await interaction.guild.unban(user)\n"
            "    async def unused_check():\n"
            "        await interaction.guild.fetch_ban(user)\n"
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("Команда /unban має перевіряти існування бану" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_clear_nested_helper_cannot_supply_input_and_permission_guards(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] += (
            "\n@bot.tree.command(name='clear')\n"
            "async def clear(interaction, count):\n"
            "    await interaction.channel.purge(limit=count)\n"
            "    async def unused_guard():\n"
            "        if count < 1 or count > 100:\n"
            "            raise ValueError('bad count')\n"
            "        if not interaction.user.guild_permissions.manage_messages:\n"
            "            raise PermissionError()\n"
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("Команда /clear має перевіряти межі кількості 1–100" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_an_unprotected_second_moderation_command(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] += (
            "\n@bot.tree.command(name='ban_member')\n"
            "async def ban_member(interaction):\n"
            "    await remove_member(interaction.guild, interaction.user)\n"
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("ban_member" in error for error in errors))

    def test_bot2_accepts_aliased_message_parameter_for_member_filter(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "async def on_message(message):",
            "async def on_message(incoming):",
        ).replace(
            "message.guild.member_count",
            "incoming.guild.member_count",
        ).replace(
            "message.content",
            "incoming.content",
        )
        self.assertEqual(
            validate_generated_project(files, bot2=True, require_discord=True),
            [],
        )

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
        files["main.py"] = files["main.py"].replace("import asyncio\n", "import asyncio\nimport dateutil\n")
        files["requirements.txt"] += "python-dateutil==2.9.0.post0\n"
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
            'if __name__ == "__main__":' + chr(10),
            "",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any('asyncio.run(main()) під if __name__' in error for error in errors))

    def test_rejects_direct_main_call_without_asyncio_entrypoint(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "asyncio.run(main())",
            "main()",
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


    def test_rejects_unnecessary_message_content_intent(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "intents = discord.Intents.default()",
            "intents = discord.Intents.default()\nintents.message_content = True",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("зайвий" in error for error in errors))

    def test_accepts_message_content_intent_for_prefix_commands(self):
        files = self.valid_files()
        newline = chr(10)
        files["main.py"] = files["main.py"].replace(
            "intents = discord.Intents.default()",
            "intents = discord.Intents.default()" + newline + "intents.message_content = True",
        ).replace(
            "async def main():",
            "@bot.command()" + newline
            + "async def ping_prefix(ctx):" + newline
            + "    await ctx.send('pong')" + newline + newline
            + "async def main():",
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertFalse(any("зайвий" in error for error in errors))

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

    def test_rejects_renamed_kick_slash_command_without_role_and_self_protection(self):
        files = self.valid_files()
        files["main.py"] += (
            "\n@bot.tree.command(name='kick')\n"
            "async def remove_member(interaction, member, guild, bot_member):\n"
            "    await member.kick()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("Команда /kick не має повного захисту" in error for error in errors))

    def test_rejects_renamed_kick_even_when_unregistered_helper_has_same_name(self):
        files = self.valid_files()
        files["main.py"] += (
            "\nasync def kick():\n"
            "    return None\n"
            "@bot.tree.command(name='kick')\n"
            "async def remove_member(interaction, member, guild, bot_member):\n"
            "    await member.kick()\n"
        )
        errors = validate_generated_project(files, require_discord=True)
        self.assertTrue(any("Команда /kick не має повного захисту" in error for error in errors))

    def test_rejects_renamed_kick_with_positional_app_commands_alias(self):
        files = self.valid_files()
        files["main.py"] += (
            "\n@app_commands.command('kick')\n"
            "async def remove_member(interaction, member, guild, bot_member):\n"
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

    def test_rejects_direct_outbound_network_client_imports(self):
        blocked_sources = (
            "import socket\n",
            "import requests\n",
            "import httpx\n",
            "from urllib.request import urlopen\n",
            "from http.client import HTTPSConnection\n",
            "import websockets\n",
            "import smtplib\n",
            "import urllib3\n",
            "import xmlrpc.client\n",
            "from imaplib import IMAP4\n",
        )
        for source in blocked_sources:
            with self.subTest(source=source):
                files = self.valid_files()
                files["helpers.py"] = source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any("мереж" in error for error in errors))

    def test_rejects_sys_modules_escape(self):
        for source in (
            "import sys\nimport os\nsys.modules['os'].system('echo unsafe')\n",
            "import sys as runtime\nruntime.modules['subprocess']\n",
            "import sys\nruntime = sys\nruntime.modules['subprocess']\n",
            "import sys\nmodules = sys.modules\n",
            "from sys import modules\nmodules['os'].system('echo unsafe')\n",
            "from sys import modules as loaded\nloaded['subprocess']\n",
            "from sys import *\nmodules['os'].system('echo unsafe')\n",
            "import sys\ngetattr(sys, 'modules')['os']\n",
            "import sys\nsys.__dict__['modules']['os']\n",
            "import sys\nvars(sys)['modules']['os']\n",
            "import sys\nvars(sys).get('modules')['os']\n",
            "import sys\nkey = input()\ngetattr(sys, key)\n",
            "import sys\nimport operator\noperator.attrgetter('modules')(sys)\n",
            "import sys\nsys.__getattribute__('modules')\n",
            "import sys\nobject.__getattribute__(sys, 'modules')\n",
        ):
            with self.subTest(source=source):
                files = self.valid_files()
                files["helpers.py"] = source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any("sys.modules" in error for error in errors))

    def test_rejects_alternate_dynamic_module_loaders(self):
        blocked_sources = (
            "import runpy\nrunpy.run_module('subprocess')\n",
            "from runpy import run_path\nrun_path('payload.py')\n",
            "import pkgutil\npkgutil.resolve_name('subprocess.Popen')\n",
            "from zipimport import zipimporter\n",
            "import pydoc\npydoc.locate('subprocess.Popen')\n",
            "import marshal\nmarshal.loads(b'')\n",
            "import code\ncode.InteractiveInterpreter().runsource('import subprocess')\n",
            "from codeop import compile_command\n",
        )
        for source in blocked_sources:
            with self.subTest(source=source):
                files = self.valid_files()
                files["helpers.py"] = source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any("обхід перевірки імпорту" in error for error in errors))

    def test_rejects_low_level_process_and_import_escape_modules(self):
        for source in (
            "import posix\n",
            "from posix import system\n",
            "import _posixsubprocess\n",
            "from _posixsubprocess import fork_exec\n",
            "import _imp\n",
            "from _imp import load_dynamic\n",
            "import pty\n",
            "from pty import spawn\n",
            "import multiprocessing\n",
            "from multiprocessing import Process\n",
        ):
            with self.subTest(source=source):
                files = self.valid_files()
                files["helpers.py"] = source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any("native API" in error or "дочірніх процесів" in error for error in errors))


    def test_rejects_process_pool_executor_import_and_aliases(self):
        blocked_sources = (
            "from concurrent.futures import ProcessPoolExecutor\nexecutor = ProcessPoolExecutor()\n",
            "from concurrent.futures import ProcessPoolExecutor as Pool\nexecutor = Pool()\n",
            "import concurrent.futures\nexecutor = concurrent.futures.ProcessPoolExecutor()\n",
            "import concurrent.futures as futures\nexecutor = futures.ProcessPoolExecutor()\n",
            "from concurrent.futures.process import ProcessPoolExecutor\nexecutor = ProcessPoolExecutor()\n",
        )
        for source in blocked_sources:
            with self.subTest(source=source):
                files = self.valid_files()
                files["helpers.py"] = source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any("дочірніх процесів" in error or "модуля створення процесів" in error for error in errors))

    def test_rejects_wildcard_and_alternate_process_pool_imports(self):
        blocked_sources = (
            "from concurrent.futures import *\nexecutor = ProcessPoolExecutor()\n",
            "from concurrent.futures.process import *\nexecutor = ProcessPoolExecutor()\n",
            "from concurrent import futures\nexecutor = futures.ProcessPoolExecutor()\n",
            "import concurrent as c\nexecutor = c.futures.ProcessPoolExecutor()\n",
            "from concurrent import futures as cf\nexecutor = cf.ProcessPoolExecutor()\n",
            "from concurrent import *\n",
        )
        for source in blocked_sources:
            with self.subTest(source=source):
                files = self.valid_files()
                files["helpers.py"] = source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any("дочірніх процесів" in error or "wildcard-імпорт" in error for error in errors))

    def test_rejects_native_ffi_imports(self):
        for source in (
            "import ctypes\n",
            "from ctypes import CDLL\n",
            "import cffi\n",
        ):
            with self.subTest(source=source):
                files = self.valid_files()
                files["helpers.py"] = source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any("native API" in error for error in errors))

    def test_rejects_aiohttp_client_session_even_when_aliased(self):
        blocked_sources = (
            "import aiohttp as http\nclient = http.ClientSession()\n",
            "from aiohttp import ClientSession as Session\nclient = Session()\n",
            "import aiohttp.client\nclient = aiohttp.client.ClientSession()\n",
            "from aiohttp.client import ClientSession as Session\nclient = Session()\n",
            "from aiohttp import request as send_request\nasync def run():\n    await send_request('GET', 'https://example.com')\n",
        )
        for source in blocked_sources:
            with self.subTest(source=source):
                files = self.valid_files()
                files["helpers.py"] = source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any("HTTP-клієнт" in error for error in errors))

    def test_rejects_asyncio_outbound_connection_api(self):
        blocked_sources = (
            "import asyncio as aio\nasync def run():\n    await aio.open_connection('example.com', 443)\n",
            "from asyncio import open_connection as connect\nasync def run():\n    await connect('example.com', 443)\n",
        )
        for source in blocked_sources:
            with self.subTest(source=source):
                files = self.valid_files()
                files["helpers.py"] = source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any("вихідні мережеві з'єднання" in error for error in errors))

    def test_allows_aiohttp_web_health_server_without_client(self):
        files = self.valid_files()
        files["main.py"] = files["main.py"].replace(
            "from aiohttp import web",
            "import aiohttp\nfrom aiohttp import web",
        )
        self.assertEqual(validate_generated_project(files, require_discord=True), [])

    def test_rejects_urllib_request_network_access_through_import_aliases(self):
        blocked_sources = (
            "from urllib import request as web_request\nweb_request.urlopen('https://example.com')\n",
            "import urllib as web\nweb.request.urlopen('https://example.com')\n",
            "import urllib as web\ngetattr(web, 'request').urlopen('https://example.com')\n",
            "import urllib as web\ngetattr = getattr\ngetattr(web, 'req' + 'uest').urlopen('https://example.com')\n",
        )
        for source in blocked_sources:
            with self.subTest(source=source):
                files = self.valid_files()
                files["helpers.py"] = source
                errors = validate_generated_project(files, require_discord=True)
                self.assertTrue(any("urllib.request" in error for error in errors))

    def test_allows_urllib_parse_without_network_request_module(self):
        files = self.valid_files()
        files["helpers.py"] = (
            "from urllib.parse import urlparse\n"
            "parsed = urlparse('https://example.com/path')\n"
        )
        self.assertEqual(validate_generated_project(files, require_discord=True), [])



    def test_rejects_lead_write_outside_transaction_even_if_function_opens_one(self):
        files = self.bot2_files("asyncpg")
        lines = files["main.py"].splitlines(keepends=True)
        lead_line = next(line for line in lines if "INSERT INTO leads" in line)
        lead_index = lines.index(lead_line)
        lines[lead_index] = "                    pass" + chr(10)
        processor_index = next(i for i, line in enumerate(lines) if line.startswith("async def process_checkpoint("))
        return_index = next(
            i for i in range(processor_index, len(lines))
            if lines[i].strip() == "return checkpoint"
        )
        lines.insert(
            return_index,
            "        " + lead_line.lstrip().replace("connection.execute", "pool.execute"),
        )
        files["main.py"] = "".join(lines)
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("транзакції" in error for error in errors), msg=repr(errors))

    def test_rejects_nested_uninvoked_storage_call_from_message_handler(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    await persist_message_and_checkpoint(message)\n",
            "    async def deferred_persistence():\n"
            "        await persist_message_and_checkpoint(message)\n",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("INSERT INTO leads" in error for error in errors))
        self.assertTrue(any("processing_checkpoints" in error for error in errors))

    def test_rejects_uninvoked_nested_transaction_helper(self):
        files = self.bot2_files("asyncpg")
        lines = files["main.py"].splitlines(keepends=True)
        lead_line = next(line for line in lines if "INSERT INTO leads" in line)
        lead_index = lines.index(lead_line)
        lines[lead_index] = "                    pass" + chr(10)
        processor_index = next(i for i, line in enumerate(lines) if line.startswith("async def process_checkpoint("))
        transaction_index = next(
            i for i in range(processor_index, len(lines))
            if "async with connection.transaction():" in lines[i]
        )
        lines[transaction_index:transaction_index + 1] = [
            "                async def deferred_writes():" + chr(10),
            "                    " + lead_line.lstrip(),
        ]
        files["main.py"] = "".join(lines)
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("транзакції" in error for error in errors), msg=repr(errors))


    def test_bot2_rejects_checkpoint_payload_persistence_hidden_in_dead_branch(self):
        files = self.bot2_files("asyncpg")
        lines = files["main.py"].splitlines(keepends=True)
        index = next(
            i for i, line in enumerate(lines)
            if 'INSERT INTO processing_checkpoints' in line
        )
        lines[index] = "            if False:" + chr(10) + "    " + lines[index]
        files["main.py"] = "".join(lines)
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("реальний вміст події" in error for error in errors),
            msg=repr(errors),
        )



    def test_bot2_rejects_dedupe_lookup_after_terminating_try_finally(self):
        files = self.bot2_files("asyncpg")
        original = "        duplicate = await is_duplicate_lead_in_database(dedupe_key)\n"
        replacement = (
            "        try:\n"
            "            return None\n"
            "        finally:\n"
            "            return None\n"
            + original
        )
        files["main.py"] = files["main.py"].replace(original, replacement)
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("dedupe_key" in error for error in errors),
            msg=repr(errors),
        )


    def test_bot2_rejects_dedupe_lookup_after_unconditional_if_return(self):
        files = self.bot2_files("asyncpg")
        original = "        duplicate = await is_duplicate_lead_in_database(dedupe_key)\n"
        replacement = (
            "        if True:\n"
            "            return None\n"
            + original
        )
        files["main.py"] = files["main.py"].replace(original, replacement)
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("dedupe_key" in error for error in errors),
            msg=repr(errors),
        )


    def test_bot2_rejects_dedupe_lookup_inside_empty_range(self):
        files = self.bot2_files("asyncpg")
        original = "        duplicate = await is_duplicate_lead_in_database(dedupe_key)\n"
        replacement = (
            "        for _ in range(0):\n"
            "            duplicate = await is_duplicate_lead_in_database(dedupe_key)\n"
        )
        files["main.py"] = files["main.py"].replace(original, replacement)
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("dedupe_key" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_dedupe_lookup_after_nonterminating_while(self):
        files = self.bot2_files("asyncpg")
        original = "        duplicate = await is_duplicate_lead_in_database(dedupe_key)\n"
        replacement = (
            "        while True:\n"
            "            continue\n"
            + original
        )
        files["main.py"] = files["main.py"].replace(original, replacement)
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("dedupe_key" in error for error in errors),
            msg=repr(errors),
        )


    def test_bot2_rejects_dedupe_lookup_after_while_with_dead_break(self):
        files = self.bot2_files("asyncpg")
        original = "        duplicate = await is_duplicate_lead_in_database(dedupe_key)\n"
        replacement = (
            "        while True:\n"
            "            if False:\n"
            "                break\n"
            "            continue\n"
            + original
        )
        files["main.py"] = files["main.py"].replace(original, replacement)
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("dedupe_key" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_dedupe_lookup_after_while_with_nested_loop_break(self):
        files = self.bot2_files("asyncpg")
        original = "        duplicate = await is_duplicate_lead_in_database(dedupe_key)\n"
        replacement = (
            "        while True:\n"
            "            for _ in range(1):\n"
            "                break\n"
            "            continue\n"
            + original
        )
        files["main.py"] = files["main.py"].replace(original, replacement)
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("dedupe_key" in error for error in errors),
            msg=repr(errors),
        )


    def test_bot2_rejects_dedupe_lookup_in_for_else_after_guaranteed_break(self):
        files = self.bot2_files("asyncpg")
        original = "        duplicate = await is_duplicate_lead_in_database(dedupe_key)\n"
        replacement = (
            "        for _ in range(1):\n"
            "            break\n"
            "        else:\n"
            + "            duplicate = await is_duplicate_lead_in_database(dedupe_key)\n"
        )
        files["main.py"] = files["main.py"].replace(original, replacement)
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("dedupe_key" in error for error in errors),
            msg=repr(errors),
        )


    def test_bot2_rejects_dedupe_lookup_inside_invalid_zero_step_range(self):
        files = self.bot2_files("asyncpg")
        original = "        duplicate = await is_duplicate_lead_in_database(dedupe_key)\n"
        replacement = (
            "        for _ in range(1, 2, 0):\n"
            + "            duplicate = await is_duplicate_lead_in_database(dedupe_key)\n"
        )
        files["main.py"] = files["main.py"].replace(original, replacement)
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("dedupe_key" in error for error in errors),
            msg=repr(errors),
        )


    def test_bot2_rejects_recovery_query_that_scans_active_leases(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            " OR (state = 'processing' AND (lease_until IS NULL OR lease_until <= clock_timestamp()))",
            " OR state = 'processing'",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("лише processing checkpoint із відсутньою або простроченою lease" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_recovery_query_that_bypasses_expired_lease_filter(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "AND (lease_until IS NULL OR lease_until <= clock_timestamp()))",
            "AND (lease_until IS NULL OR lease_until <= clock_timestamp())) OR state = 'processing'",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("лише processing checkpoint із відсутньою або простроченою lease" in error for error in errors),
            msg=repr(errors),
        )


    def test_bot2_rejects_recovery_lease_filter_hidden_in_sql_comment(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "(lease_until IS NULL OR lease_until <= clock_timestamp())",
            "/* lease_until IS NULL OR lease_until <= clock_timestamp() */ TRUE",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("лише processing checkpoint із відсутньою або простроченою lease" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_recovery_holding_pool_connection_during_replay(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    pending = await pool.fetch(\"SELECT event_key, guild_id, channel_id, message_id, content FROM processing_checkpoints WHERE state = 'pending' OR (state = 'processing' AND (lease_until IS NULL OR lease_until <= clock_timestamp()))\")\n"
            "    if pending:\n"
            "        for checkpoint in pending:\n"
            "            await process_checkpoint(checkpoint)\n",
            "    async with pool.acquire() as connection:\n"
            "        pending = await connection.fetch(\"SELECT event_key, guild_id, channel_id, message_id, content FROM processing_checkpoints WHERE state = 'pending' OR (state = 'processing' AND (lease_until IS NULL OR lease_until <= clock_timestamp()))\")\n"
            "        if pending:\n"
            "            for checkpoint in pending:\n"
            "                await process_checkpoint(checkpoint)\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("не повинна утримувати pool.acquire()" in error for error in errors),
            msg=repr(errors),
        )
    def test_bot2_rejects_recovery_holding_pool_connection_through_helper(self):
        files = self.bot2_files("asyncpg")
        old = (
            "async def recover_incomplete_checkpoints():\n"
            "    pending = await pool.fetch(\"SELECT event_key, guild_id, channel_id, message_id, content FROM processing_checkpoints WHERE state = 'pending' OR (state = 'processing' AND (lease_until IS NULL OR lease_until <= clock_timestamp()))\")\n"
            "    if pending:\n"
            "        for checkpoint in pending:\n"
            "            await process_checkpoint(checkpoint)\n"
        )
        new = (
            "async def replay_pending_checkpoints(pending):\n"
            "    for checkpoint in pending:\n"
            "        await process_checkpoint(checkpoint)\n"
            "async def recover_incomplete_checkpoints():\n"
            "    async with pool.acquire() as connection:\n"
            "        pending = await connection.fetch(\"SELECT event_key, guild_id, channel_id, message_id, content FROM processing_checkpoints WHERE state = 'pending' OR (state = 'processing' AND (lease_until IS NULL OR lease_until <= clock_timestamp()))\")\n"
            "        await replay_pending_checkpoints(pending)\n"
        )
        self.assertIn(old, files["main.py"])
        files["main.py"] = files["main.py"].replace(old, new, 1)
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("не повинна утримувати pool.acquire()" in error for error in errors),
            msg=repr(errors),
        )


    def test_bot2_rejects_recovery_holding_aliased_pool_connection_during_replay(self):
        files = self.bot2_files("asyncpg")
        old = (
            "async def recover_incomplete_checkpoints():\n"
            "    pending = await pool.fetch(\"SELECT event_key, guild_id, channel_id, message_id, content FROM processing_checkpoints WHERE state = 'pending' OR (state = 'processing' AND (lease_until IS NULL OR lease_until <= clock_timestamp()))\")\n"
            "    if pending:\n"
            "        for checkpoint in pending:\n"
            "            await process_checkpoint(checkpoint)\n"
        )
        new = (
            "async def recover_incomplete_checkpoints():\n"
            "    database_pool = pool\n"
            "    async with database_pool.acquire() as connection:\n"
            "        pending = await connection.fetch(\"SELECT event_key, guild_id, channel_id, message_id, content FROM processing_checkpoints WHERE state = 'pending' OR (state = 'processing' AND (lease_until IS NULL OR lease_until <= clock_timestamp()))\")\n"
            "        if pending:\n"
            "            for checkpoint in pending:\n"
            "                await process_checkpoint(checkpoint)\n"
        )
        self.assertIn(old, files["main.py"])
        files["main.py"] = files["main.py"].replace(old, new, 1)
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("не повинна утримувати pool.acquire()" in error for error in errors),
            msg=repr(errors),
        )


    def test_bot2_rejects_recovery_not_wired_into_startup(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    await recover_incomplete_checkpoints()\n",
            "",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any(
            "main() має викликати recover_incomplete_checkpoints()" in error
            for error in errors
        ), msg=repr(errors))

    def test_bot2_rejects_unawaited_checkpoint_claim(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "claim = await pool.fetchrow(\"UPDATE processing_checkpoints",
            "claim = pool.fetchrow(\"UPDATE processing_checkpoints",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("атомарно захоплювати pending" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_unawaited_checkpoint_completion(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "completed = await connection.fetchrow(\"UPDATE processing_checkpoints",
            "completed = connection.fetchrow(\"UPDATE processing_checkpoints",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("позначати контрольну точку як processed/completed" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_unawaited_checkpoint_insert_in_persistence_transaction(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "await connection.execute(\"INSERT INTO processing_checkpoints",
            "connection.execute(\"INSERT INTO processing_checkpoints",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("payload повідомлення й pending checkpoint" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_message_handler_without_checkpoint_persistence(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    await persist_message_and_checkpoint(message)\n",
            "",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any(
            "on_message() має викликати persist_message_and_checkpoint()" in error
            for error in errors
        ))

    def test_bot2_rejects_persistence_without_processing_checkpoint(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    await process_checkpoint({'event_key': str(message.id)",
            "    pass # checkpoint processing removed",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any(
            "persist_message_and_checkpoint() має викликати process_checkpoint()" in error
            for error in errors
        ))

    def test_bot2_rejects_unawaited_message_checkpoint_persistence(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "await persist_message_and_checkpoint(message)",
            "persist_message_and_checkpoint(message)",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any(
            "on_message() має викликати persist_message_and_checkpoint()" in error
            for error in errors
        ))

    def test_bot2_rejects_unawaited_checkpoint_processing(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "await process_checkpoint({'event_key': str(message.id)",
            "process_checkpoint({'event_key': str(message.id)",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any(
            "persist_message_and_checkpoint() має викликати process_checkpoint()" in error
            for error in errors
        ))

    def test_bot2_rejects_unawaited_recovery_replay(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "await process_checkpoint(checkpoint)",
            "process_checkpoint(checkpoint)",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any(
            "recover_incomplete_checkpoints() має викликати process_checkpoint()" in error
            for error in errors
        ))

    def test_bot2_rejects_recovery_without_replaying_checkpoints(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "            await process_checkpoint(checkpoint)\n",
            "            pass # checkpoint replay removed\n",
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any(
            "recover_incomplete_checkpoints() має викликати process_checkpoint()" in error
            for error in errors
        ))


    def test_bot2_rejects_checkpoint_pipeline_call_in_unreachable_branch(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    await recover_incomplete_checkpoints()\n",
            "    if False:\n"
            "        await recover_incomplete_checkpoints()\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any(
            "main() має викликати recover_incomplete_checkpoints()" in error
            for error in errors
        ))


    def test_bot2_rejects_checkpoint_completion_without_processing_state_guard(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "UPDATE processing_checkpoints SET state = 'processed' WHERE event_key = $1 AND state = 'processing' AND lease_owner = $2 AND lease_until > clock_timestamp() RETURNING event_key",
            "UPDATE processing_checkpoints SET state = 'processed' WHERE event_key = $1 AND lease_owner = $2 AND lease_until > clock_timestamp() RETURNING event_key",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("позначати контрольну точку як processed/completed" in error for error in errors))

    def test_bot2_rejects_checkpoint_completion_without_returned_row(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "UPDATE processing_checkpoints SET state = 'processed' WHERE event_key = $1 AND state = 'processing' AND lease_owner = $2 AND lease_until > clock_timestamp() RETURNING event_key",
            "UPDATE processing_checkpoints SET state = 'processed' WHERE event_key = $1 AND state = 'processing' AND lease_owner = $2 AND lease_until > clock_timestamp()",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("позначати контрольну точку як processed/completed" in error for error in errors))


    def test_bot2_rejects_unchecked_checkpoint_completion_result(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "                if completed is None:\n"
            "                    raise RuntimeError('checkpoint lease lost before commit')\n",
            "",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("перевіряти результат fenced UPDATE всередині тієї самої транзакції" in error for error in errors))


    def test_bot2_rejects_checkpoint_completion_failure_check_outside_transaction(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "                if completed is None:\n"
            "                    raise RuntimeError('checkpoint lease lost before commit')\n",
            "",
            1,
        ).replace(
            "        return checkpoint\n",
            "        if completed is None:\n"
            "            raise RuntimeError('checkpoint lease lost before commit')\n"
            "        return checkpoint\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("перевіряти результат fenced UPDATE всередині тієї самої транзакції" in error for error in errors))


    def test_bot2_rejects_unreachable_checkpoint_completion_raise(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "                    raise RuntimeError('checkpoint lease lost before commit')\n",
            "                    if False:\n"
            "                        raise RuntimeError('checkpoint lease lost before commit')\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("перевіряти результат fenced UPDATE всередині тієї самої транзакції" in error for error in errors))


    def test_bot2_rejects_rollback_guard_in_separate_transaction(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "                if completed is None:\n"
            "                    raise RuntimeError('checkpoint lease lost before commit')\n",
            "",
            1,
        ).replace(
            "        return checkpoint\n",
            "            async with connection.transaction():\n"
            "                other_completed = await connection.fetchrow(\"UPDATE processing_checkpoints SET state = 'processed' WHERE event_key = $1 AND state = 'processing' AND lease_owner = $2 AND lease_until > clock_timestamp() RETURNING event_key\", checkpoint['event_key'], worker_id)\n"
            "                if other_completed is None:\n"
            "                    raise RuntimeError('other transaction')\n"
            "        return checkpoint\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("перевіряти результат fenced UPDATE всередині тієї самої транзакції" in error for error in errors))


    def test_bot2_rejects_raise_for_unfenced_checkpoint_update_result(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "                if completed is None:\n"
            "                    raise RuntimeError('checkpoint lease lost before commit')\n",
            "                other_completed = await connection.fetchrow(\"UPDATE processing_checkpoints SET state = 'processed' WHERE event_key = $1 AND state = 'processing' RETURNING event_key\", checkpoint['event_key'])\n"
            "                if other_completed is None:\n"
            "                    raise RuntimeError('unfenced completion result')\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(any("перевіряти результат fenced UPDATE всередині тієї самої транзакції" in error for error in errors))


    def test_bot2_rejects_recovery_cleanup_hidden_in_uninvoked_nested_helper(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "        recovery_task.cancel()\n"
            "        try:\n"
            "            await recovery_task\n"
            "        except asyncio.CancelledError:\n"
            "            pass",
            "        async def cleanup_recovery_task():\n"
            "            recovery_task.cancel()\n"
            "            try:\n"
            "                await recovery_task\n"
            "            except asyncio.CancelledError:\n"
            "                pass",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("скасовувати recovery_task і await-ити її у finally" in error for error in errors),
            msg=repr(errors),
        )


    def test_bot2_rejects_checkpoint_processing_after_heartbeat_lease_loss(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "        if lease_lost.is_set():\n"
            "            raise RuntimeError('checkpoint lease lost')\n",
            "",
            1,
        ).replace(
            "                if lease_lost.is_set():\n"
            "                    raise RuntimeError('checkpoint lease lost')\n",
            "",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("періодичне поновлення lease" in error for error in errors),
            msg=repr(errors),
        )

    def test_bot2_rejects_heartbeat_started_before_checkpoint_claim(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "    claim = await pool.fetchrow(",
            "    lease_lost = asyncio.Event()\n"
            "    heartbeat = asyncio.create_task(renew_checkpoint_lease(checkpoint['event_key'], worker_id, lease_lost))\n"
            "    claim = await pool.fetchrow(",
            1,
        ).replace(
            "    lease_lost = asyncio.Event()\n"
            "    heartbeat = asyncio.create_task(renew_checkpoint_lease(checkpoint['event_key'], worker_id, lease_lost))\n"
            "    try:\n",
            "    try:\n",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("періодичне поновлення lease" in error for error in errors),
            msg=repr(errors),
        )


    def test_bot2_rejects_cancelled_error_handler_unrelated_to_recovery_task(self):
        files = self.bot2_files("asyncpg")
        files["main.py"] = files["main.py"].replace(
            "        recovery_task.cancel()\n"
            "        try:\n"
            "            await recovery_task\n"
            "        except asyncio.CancelledError:\n"
            "            pass",
            "        recovery_task.cancel()\n"
            "        try:\n"
            "            await recovery_task\n"
            "        except RuntimeError:\n"
            "            pass\n"
            "        try:\n"
            "            await asyncio.sleep(0)\n"
            "        except asyncio.CancelledError:\n"
            "            pass",
            1,
        )
        errors = validate_generated_project(files, bot2=True, require_discord=True)
        self.assertTrue(
            any("скасовувати recovery_task і await-ити її у finally" in error for error in errors),
            msg=repr(errors),
        )


if __name__ == "__main__":
    unittest.main()