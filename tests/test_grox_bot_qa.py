import unittest

from grox_bot_qa import repair_project_until_valid, select_repair_targets, validate_project_static


class StaticProjectQATests(unittest.TestCase):
    def valid_discord_project(self):
        return {
            "main.py": (
                "import os\n"
                "import discord\n"
                "from discord.ext import commands\n"
                "TOKEN = os.getenv('DISCORD_TOKEN')\n"
                "bot = commands.Bot(command_prefix='!', intents=discord.Intents.default())\n"
                "@bot.event\n"
                "async def on_ready():\n"
                "    print('connected')\n"
                "if __name__ == '__main__':\n"
                "    bot.run(TOKEN)\n"
            ),
            "requirements.txt": "discord.py\n",
            "README.md": "Discord bot setup. Set DISCORD_TOKEN in Environment Variables.\n",
        }

    def test_accepts_basic_discord_project(self):
        errors = validate_project_static(
            self.valid_discord_project(), require_discord=True
        )
        self.assertEqual(errors, [])

    def test_detects_syntax_error_in_any_python_file(self):
        files = self.valid_discord_project()
        files["helpers.py"] = "def broken(:\n    pass\n"
        errors = validate_project_static(files, require_discord=True)
        self.assertTrue(any("helpers.py" in error and "синтаксична" in error for error in errors))

    def test_accepts_py_cord_as_discord_import_dependency(self):
        files = self.valid_discord_project()
        files["requirements.txt"] = 'py-cord[voice]>=2.3; python_version >= "3.10"\n'
        self.assertEqual(
            validate_project_static(files, require_discord=True), []
        )

    def test_detects_missing_import_dependency(self):
        files = self.valid_discord_project()
        files["main.py"] = files["main.py"].replace("import os\n", "import aiohttp\nimport os\n")
        errors = validate_project_static(files, require_discord=True)
        self.assertTrue(any("aiohttp" in error and "requirements.txt" in error for error in errors))

    def test_detects_dangerous_import(self):
        files = self.valid_discord_project()
        files["main.py"] = files["main.py"].replace("import os\n", "import os\nimport subprocess\n")
        errors = validate_project_static(files, require_discord=True)
        self.assertTrue(any("subprocess" in error for error in errors))

    def test_detects_aliased_os_system_import(self):
        files = self.valid_discord_project()
        files["main.py"] = files["main.py"].replace(
            "import os\n", "from os import system as shell\nimport os\n"
        ).replace(
            "TOKEN = os.getenv('DISCORD_TOKEN')",
            "TOKEN = os.getenv('DISCORD_TOKEN')\nshell('echo unsafe')",
        )
        errors = validate_project_static(files, require_discord=True)
        self.assertTrue(any("os.system" in error for error in errors))

    def test_detects_aliased_os_module_system_call(self):
        files = self.valid_discord_project()
        files["main.py"] = files["main.py"].replace(
            "import os\n", "import os as operating_system\n"
        ).replace(
            "TOKEN = os.getenv('DISCORD_TOKEN')",
            "operating_system.getenv('DISCORD_TOKEN')",
        ).replace(
            "bot.run(TOKEN)", "operating_system.system('echo unsafe')\nbot.run(TOKEN)"
        )
        errors = validate_project_static(files, require_discord=True)
        self.assertTrue(any("os.system" in error for error in errors))

    def test_detects_hardcoded_secret(self):
        files = self.valid_discord_project()
        files["main.py"] = files["main.py"].replace(
            "TOKEN = os.getenv('DISCORD_TOKEN')",
            "BOT_CREDENTIAL = 'MTEyMzQ1Njc4OTAxMjM0NTY3ODkw.abcdef.abcdefghijklmnopqrstuv'",
        )
        errors = validate_project_static(files, require_discord=True)
        self.assertTrue(any("секрет" in error or "токен" in error for error in errors))

    def test_detects_annotated_hardcoded_secret(self):
        files = self.valid_discord_project()
        files["main.py"] = files["main.py"].replace(
            "TOKEN = os.getenv('DISCORD_TOKEN')",
            "TOKEN: str = 'this-is-a-long-hardcoded-secret'",
        )
        errors = validate_project_static(files, require_discord=True)
        self.assertTrue(any("секрет" in error or "токен" in error for error in errors))

    def test_accepts_async_main_with_awaited_discord_start(self):
        files = self.valid_discord_project()
        files["main.py"] = files["main.py"].replace(
            "import os\n", "import asyncio\nimport os\n"
        ).replace(
            "if __name__ == '__main__':\n    bot.run(TOKEN)",
            "async def main():\n    await bot.start(TOKEN)\n"
            "if __name__ == '__main__':\n    asyncio.run(main())",
        )
        self.assertEqual(
            validate_project_static(files, require_discord=True), []
        )

    def test_rejects_unrelated_imported_bot_class_as_discord_client(self):
        files = self.valid_discord_project()
        files["main.py"] = files["main.py"].replace(
            "from discord.ext import commands",
            "from unrelated_lib import Bot",
        ).replace(
            "commands.Bot(", "Bot("
        )
        files["requirements.txt"] += "unrelated-lib\n"
        errors = validate_project_static(files, require_discord=True)
        self.assertTrue(any("Discord Bot/Client" in error for error in errors))

    def test_rejects_gateway_call_inside_unused_function(self):
        files = self.valid_discord_project()
        files["main.py"] = files["main.py"].replace(
            "    bot.run(TOKEN)\n", "    pass\n"
        ) + "\ndef unused_startup():\n    bot.run(TOKEN)\n"
        errors = validate_project_static(files, require_discord=True)
        self.assertTrue(any("Gateway" in error for error in errors))

    def test_rejects_discord_gateway_start_without_token(self):
        files = self.valid_discord_project()
        files["main.py"] = files["main.py"].replace("bot.run(TOKEN)", "bot.run()")
        errors = validate_project_static(files, require_discord=True)
        self.assertTrue(any("Gateway" in error for error in errors))

    def test_accepts_discord_gateway_token_keyword_argument(self):
        files = self.valid_discord_project()
        files["main.py"] = files["main.py"].replace(
            "bot.run(TOKEN)", "bot.run(token=TOKEN)"
        )
        self.assertEqual(validate_project_static(files, require_discord=True), [])

    def test_detects_missing_discord_gateway_start(self):
        files = self.valid_discord_project()
        files["main.py"] = files["main.py"].replace("    bot.run(TOKEN)\n", "    print('not started')\n")
        errors = validate_project_static(files, require_discord=True)
        self.assertTrue(any("Gateway" in error for error in errors))

    def test_detects_unfinished_placeholder_function(self):
        files = self.valid_discord_project()
        files["main.py"] += "\ndef unfinished_feature():\n    pass\n"
        errors = validate_project_static(files, require_discord=True)
        self.assertTrue(any("unfinished_feature" in error and "pass" in error for error in errors))

    def test_detects_todo_marker(self):
        files = self.valid_discord_project()
        files["main.py"] += "\n# TODO: implement permission checks\n"
        errors = validate_project_static(files, require_discord=True)
        self.assertTrue(any("TODO" in error for error in errors))

    def test_rejects_missing_readme(self):
        files = self.valid_discord_project()
        del files["README.md"]
        errors = validate_project_static(files, require_discord=True)
        self.assertTrue(any("README.md" in error for error in errors))

    def test_rejects_missing_discord_token_environment_variable(self):
        files = self.valid_discord_project()
        files["main.py"] = files["main.py"].replace(
            "TOKEN = os.getenv('DISCORD_TOKEN')",
            "TOKEN = 'hardcoded-placeholder-token'",
        )
        errors = validate_project_static(files, require_discord=True)
        self.assertTrue(any("DISCORD_TOKEN" in error for error in errors))


    def test_accepts_os_environ_get_for_discord_token(self):
        files = self.valid_discord_project()
        files["main.py"] = files["main.py"].replace(
            "os.getenv('DISCORD_TOKEN')",
            "os.environ.get('DISCORD_TOKEN')",
        )
        self.assertEqual(
            validate_project_static(files, require_discord=True), []
        )

    def test_accepts_aliased_getenv_and_constant_token_name(self):
        files = self.valid_discord_project()
        files["main.py"] = files["main.py"].replace(
            "import os\n", "from os import getenv as read_env\n"
        ).replace(
            "TOKEN = os.getenv('DISCORD_TOKEN')",
            "TOKEN_ENV = 'DISCORD_TOKEN'\nTOKEN = read_env(TOKEN_ENV)",
        )
        self.assertEqual(
            validate_project_static(files, require_discord=True), []
        )

    def test_accepts_aliased_discord_bot_constructor(self):
        files = self.valid_discord_project()
        files["main.py"] = files["main.py"].replace(
            "from discord.ext import commands",
            "from discord.ext.commands import Bot as DiscordBot",
        ).replace(
            "commands.Bot(", "DiscordBot("
        )
        self.assertEqual(
            validate_project_static(files, require_discord=True), []
        )

    def test_accepts_discord_autosharded_client(self):
        files = self.valid_discord_project()
        files["main.py"] = files["main.py"].replace(
            "from discord.ext import commands",
            "from discord import AutoShardedClient as ShardedClient",
        ).replace(
            "commands.Bot(", "ShardedClient("
        )
        self.assertEqual(
            validate_project_static(files, require_discord=True), []
        )

    def test_accepts_aliased_discord_commands_module(self):
        files = self.valid_discord_project()
        files["main.py"] = files["main.py"].replace(
            "from discord.ext import commands",
            "import discord.ext.commands as cmd",
        ).replace(
            "commands.Bot(", "cmd.Bot("
        )
        self.assertEqual(
            validate_project_static(files, require_discord=True), []
        )

    def test_rejects_unrelated_run_call_as_discord_gateway_start(self):
        files = self.valid_discord_project()
        files["main.py"] = files["main.py"].replace(
            "bot.run(TOKEN)", "runner.run()"
        )
        errors = validate_project_static(files, require_discord=True)
        self.assertTrue(any("Gateway" in error for error in errors))

    def test_selects_helper_file_that_failed_static_qa(self):
        files = {
            'main.py': 'import os\n',
            'helpers.py': 'def helper():\n    pass\n',
            'requirements.txt': '',
            'README.md': '',
        }
        targets = select_repair_targets(files, ['helpers.py: syntax error'])
        self.assertIn('helpers.py', targets)
        self.assertIn('requirements.txt', targets)
        self.assertIn('README.md', targets)
        self.assertNotIn('main.py', targets)

    def test_selects_requirements_for_missing_import_dependency(self):
        files = {
            'main.py': 'import aiohttp\n',
            'requirements.txt': 'discord.py\n',
            'README.md': 'Discord setup',
        }
        targets = select_repair_targets(
            files,
            ["Імпорт 'aiohttp' не має очевидної залежності в requirements.txt."]
        )
        self.assertEqual(targets, ["requirements.txt"])

    def test_selects_multiple_failed_python_modules(self):
        files = {'main.py': 'pass', 'helpers.py': 'pass', 'cogs/moderation.py': 'pass', 'requirements.txt': 'discord.py', 'README.md': 'Discord'}
        targets = select_repair_targets(files, ['helpers.py: unsafe import', 'cogs/moderation.py: placeholder'])
        self.assertEqual(targets, ['helpers.py', 'cogs/moderation.py'])

    def test_selects_truncated_file(self):
        files = {'main.py': 'pass', 'requirements.txt': 'discord.py', 'README.md': 'Discord'}
        targets = select_repair_targets(files, ['Groq truncated'], truncated_target='README.md')
        self.assertEqual(targets, ['README.md'])


class RepairPipelineTests(unittest.IsolatedAsyncioTestCase):
    def valid_discord_project(self):
        main = "\n".join([
            "import os",
            "import discord",
            "from discord.ext import commands",
            "TOKEN = os.getenv('DISCORD_TOKEN')",
            "bot = commands.Bot(command_prefix='!', intents=discord.Intents.default())",
            "@bot.event",
            "async def on_ready():",
            "    print('connected')",
            "if __name__ == '__main__':",
            "    bot.run(TOKEN)",
        ])
        return {
            "main.py": main,
            "requirements.txt": "discord.py",
            "README.md": "Discord bot setup. Set DISCORD_TOKEN in Environment Variables.",
        }

    def extract_main_file(self, raw):
        marker = "===FILE: main.py==="
        if marker not in raw:
            return {}
        return {"main.py": raw.split(marker, 1)[1].strip()}

    def extract_one_file(self, raw):
        marker = "===FILE: helpers.py==="
        if marker not in raw:
            return {}
        return {"helpers.py": raw.split(marker, 1)[1].strip()}

    async def test_repair_is_requested_and_revalidated_until_valid(self):
        calls = []
        files = {
            "main.py": "print('main')",
            "helpers.py": "def helper(:",
            "requirements.txt": "discord.py",
            "README.md": "Discord setup",
        }

        async def request_repair(targets, current, errors, round_no, max_rounds):
            calls.append((targets, errors, round_no))
            return {
                "content": "===FILE: helpers.py===\ndef helper():\n    return 42",
                "finish_reason": "stop",
            }

        def validate(project):
            return [] if "return 42" in project["helpers.py"] else ["helpers.py: syntax error"]

        repaired = await repair_project_until_valid(
            files, ["helpers.py: syntax error"],
            request_repair=request_repair,
            extract_files=self.extract_one_file,
            validate_files=validate,
            max_rounds=3,
        )
        self.assertEqual(calls[0][0], ["helpers.py"])
        self.assertEqual(calls[0][2], 1)
        self.assertIn("return 42", repaired["helpers.py"])

    async def test_initial_project_is_revalidated_even_without_supplied_errors(self):
        calls = []

        async def request_repair(targets, current, errors, round_no, max_rounds):
            calls.append((list(targets), list(errors)))
            return {
                "content": "===FILE: helpers.py===\ndef helper():\n    return 42",
                "finish_reason": "stop",
            }

        def validate(project):
            return [] if "return 42" in project["helpers.py"] else ["helpers.py: syntax error"]

        repaired = await repair_project_until_valid(
            {
                "main.py": "print('main')",
                "helpers.py": "def helper(:",
                "requirements.txt": "discord.py",
                "README.md": "Discord setup",
            },
            [],
            request_repair=request_repair,
            extract_files=self.extract_one_file,
            validate_files=validate,
            max_rounds=2,
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], ["helpers.py"])
        self.assertIn("return 42", repaired["helpers.py"])

    async def test_unresolved_error_after_max_rounds_raises_and_returns_no_project(self):
        calls = []

        async def request_repair(targets, current, errors, round_no, max_rounds):
            calls.append(round_no)
            return {
                "content": "===FILE: helpers.py===\ndef helper(:",
                "finish_reason": "stop",
            }

        with self.assertRaisesRegex(RuntimeError, "НЕ опубліковано"):
            await repair_project_until_valid(
                {
                    "main.py": "print('main')",
                    "helpers.py": "def helper(:",
                    "requirements.txt": "discord.py",
                    "README.md": "Discord setup",
                },
                ["helpers.py: syntax error"],
                request_repair=request_repair,
                extract_files=self.extract_one_file,
                validate_files=lambda project: ["helpers.py: syntax error"],
                max_rounds=3,
            )
        self.assertEqual(calls, [1, 2, 3])

    async def test_partial_repair_response_is_never_accepted(self):
        calls = []

        async def request_repair(targets, current, errors, round_no, max_rounds):
            calls.append(round_no)
            return {"content": "Here is an explanation, no file marker", "finish_reason": "stop"}

        with self.assertRaises(RuntimeError):
            await repair_project_until_valid(
                {
                    "main.py": "print('main')",
                    "helpers.py": "broken",
                    "requirements.txt": "discord.py",
                    "README.md": "Discord setup",
                },
                ["helpers.py: syntax error"],
                request_repair=request_repair,
                extract_files=self.extract_one_file,
                validate_files=lambda project: [],
                max_rounds=2,
            )
        self.assertEqual(calls, [1, 2])

    async def test_truncated_initial_response_targets_last_started_file(self):
        requested = []

        async def request_repair(targets, current, errors, round_no, max_rounds):
            requested.extend(targets)
            return {
                "content": "===FILE: README.md===\nDiscord setup with environment variables",
                "finish_reason": "stop",
            }

        repaired = await repair_project_until_valid(
            {
                "main.py": "print('main')",
                "requirements.txt": "discord.py",
                "README.md": "partial",
            },
            [],
            request_repair=request_repair,
            extract_files=lambda raw: {"README.md": raw.split("===FILE: README.md===", 1)[1].strip()},
            validate_files=lambda project: [],
            max_rounds=2,
            initial_result="===FILE: main.py===\nprint('main')\n===FILE: README.md===\npartial",
            initial_truncated=True,
        )
        self.assertEqual(requested, ["README.md"])
        self.assertIn("Discord setup", repaired["README.md"])

    async def test_groq_request_failure_retries_same_target_file(self):
        calls = []

        async def request_repair(targets, current, errors, round_no, max_rounds):
            calls.append((list(targets), round_no))
            if round_no == 1:
                raise TimeoutError("temporary")
            return {
                "content": "===FILE: helpers.py===\ndef helper():\n    return 42",
                "finish_reason": "stop",
            }

        repaired = await repair_project_until_valid(
            {
                "main.py": "print('main')",
                "helpers.py": "broken",
                "requirements.txt": "discord.py",
                "README.md": "Discord setup",
            },
            ["helpers.py: syntax error"],
            request_repair=request_repair,
            extract_files=self.extract_one_file,
            validate_files=lambda project: [] if "return 42" in project["helpers.py"] else ["helpers.py: syntax error"],
            max_rounds=3,
        )
        self.assertEqual(calls, [(["helpers.py"], 1), (["helpers.py"], 2)])
        self.assertIn("return 42", repaired["helpers.py"])

    async def test_truncated_repair_retries_same_target_without_merging_partial_file(self):
        calls = []

        async def request_repair(targets, current, errors, round_no, max_rounds):
            calls.append((list(targets), current["helpers.py"], round_no))
            return {
                "content": "===FILE: helpers.py===\ndef helper():\n    return 42",
                "finish_reason": "length" if round_no == 1 else "stop",
            }

        repaired = await repair_project_until_valid(
            {
                "main.py": "print('main')",
                "helpers.py": "broken",
                "requirements.txt": "discord.py",
                "README.md": "Discord setup",
            },
            ["helpers.py: syntax error"],
            request_repair=request_repair,
            extract_files=self.extract_one_file,
            validate_files=lambda project: [] if "return 42" in project["helpers.py"] else ["helpers.py: syntax error"],
            max_rounds=3,
        )
        self.assertEqual(calls[0][0], ["helpers.py"])
        self.assertEqual(calls[0][1], "broken")
        self.assertEqual(calls[1][0], ["helpers.py"])
        self.assertEqual(calls[1][1], "broken")
        self.assertIn("return 42", repaired["helpers.py"])


    async def test_file_extraction_error_retries_same_targets_without_mutation(self):
        calls = []
        extraction_calls = []

        async def request_repair(targets, current, errors, round_no, max_rounds):
            calls.append((list(targets), current["helpers.py"], round_no))
            return {
                "content": "===FILE: helpers.py===\ndef helper():\n    return 42",
                "finish_reason": "stop",
            }

        def extract(raw):
            extraction_calls.append(raw)
            if len(extraction_calls) == 1:
                raise ValueError("malformed response")
            return self.extract_one_file(raw)

        repaired = await repair_project_until_valid(
            {
                "main.py": "print('main')",
                "helpers.py": "broken",
                "requirements.txt": "discord.py",
                "README.md": "Discord setup",
            },
            ["helpers.py: syntax error"],
            request_repair=request_repair,
            extract_files=extract,
            validate_files=lambda project: (
                [] if "return 42" in project["helpers.py"]
                else ["helpers.py: syntax error"]
            ),
            max_rounds=3,
        )
        self.assertEqual(calls, [
            (["helpers.py"], "broken", 1),
            (["helpers.py"], "broken", 2),
        ])
        self.assertEqual(len(extraction_calls), 2)
        self.assertIn("return 42", repaired["helpers.py"])


    async def test_broken_discord_project_is_repaired_by_mocked_groq_and_revalidated(self):
        files = self.valid_discord_project()
        files["main.py"] = "import discord\nbot = (\n"
        original_main = files["main.py"]
        calls = []

        async def mocked_groq(targets, current, errors, round_no, max_rounds):
            calls.append((list(targets), list(errors), round_no))
            self.assertEqual(current["main.py"], original_main)
            self.assertTrue(any("синтаксична помилка" in error for error in errors))
            return {
                "content": "===FILE: main.py===\n" + self.valid_discord_project()["main.py"],
                "finish_reason": "stop",
            }

        repaired = await repair_project_until_valid(
            files,
            [],
            request_repair=mocked_groq,
            extract_files=self.extract_main_file,
            validate_files=lambda project: validate_project_static(
                project, require_discord=True
            ),
            max_rounds=3,
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], ["main.py"])
        self.assertEqual(calls[0][2], 1)
        self.assertEqual(
            validate_project_static(repaired, require_discord=True), []
        )
        self.assertEqual(files["main.py"], original_main)

    async def test_broken_discord_project_failing_three_repairs_is_rejected(self):
        files = self.valid_discord_project()
        files["main.py"] = "import discord\nbot = (\n"
        original_files = dict(files)
        calls = []

        async def mocked_groq(targets, current, errors, round_no, max_rounds):
            calls.append(round_no)
            return {
                "content": "===FILE: main.py===\nimport discord\nbot = (\n",
                "finish_reason": "stop",
            }

        with self.assertRaisesRegex(RuntimeError, "НЕ опубліковано"):
            await repair_project_until_valid(
                files,
                [],
                request_repair=mocked_groq,
                extract_files=self.extract_main_file,
                validate_files=lambda project: validate_project_static(
                    project, require_discord=True
                ),
                max_rounds=3,
            )
        self.assertEqual(calls, [1, 2, 3])
        self.assertEqual(files, original_files)

    async def test_valid_initial_project_returns_without_calling_groq(self):
        async def unexpected_repair(*args, **kwargs):
            self.fail("Groq must not be called for an already valid project")

        files = {
            "main.py": "print('ready')",
            "requirements.txt": "discord.py",
            "README.md": "Discord setup",
        }
        result = await repair_project_until_valid(
            files,
            [],
            request_repair=unexpected_repair,
            extract_files=self.extract_one_file,
            validate_files=lambda project: [],
            max_rounds=3,
        )
        self.assertEqual(result, files)



if __name__ == "__main__":
    unittest.main()
