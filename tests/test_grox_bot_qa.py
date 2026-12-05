import unittest

from grox_bot_qa import select_repair_targets, validate_project_static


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

    def test_detects_hardcoded_secret(self):
        files = self.valid_discord_project()
        files["main.py"] = files["main.py"].replace(
            "TOKEN = os.getenv('DISCORD_TOKEN')",
            "BOT_CREDENTIAL = 'MTEyMzQ1Njc4OTAxMjM0NTY3ODkw.abcdef.abcdefghijklmnopqrstuv'",
        )
        errors = validate_project_static(files, require_discord=True)
        self.assertTrue(any("секрет" in error or "токен" in error for error in errors))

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


    def test_selects_helper_file_that_failed_static_qa(self):
        files = {
            'main.py': 'import os\\n',
            'helpers.py': 'def helper():\\n    pass\\n',
            'requirements.txt': '',
            'README.md': '',
        }
        targets = select_repair_targets(files, ['helpers.py: syntax error'])
        self.assertIn('helpers.py', targets)
        self.assertIn('requirements.txt', targets)
        self.assertIn('README.md', targets)
        self.assertNotIn('main.py', targets)

    def test_selects_multiple_failed_python_modules(self):
        files = {'main.py': 'pass', 'helpers.py': 'pass', 'cogs/moderation.py': 'pass', 'requirements.txt': 'discord.py', 'README.md': 'Discord'}
        targets = select_repair_targets(files, ['helpers.py: unsafe import', 'cogs/moderation.py: placeholder'])
        self.assertEqual(targets, ['helpers.py', 'cogs/moderation.py'])

    def test_selects_truncated_file(self):
        files = {'main.py': 'pass', 'requirements.txt': 'discord.py', 'README.md': 'Discord'}
        targets = select_repair_targets(files, ['Groq truncated'], truncated_target='README.md')
        self.assertEqual(targets, ['README.md'])

if __name__ == "__main__":
    unittest.main()
