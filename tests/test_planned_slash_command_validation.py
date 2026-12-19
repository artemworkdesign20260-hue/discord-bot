import json
import unittest

from project_generation import _validate_planned_slash_commands


class PlannedSlashCommandValidationTests(unittest.TestCase):
    def plan(self, commands):
        return json.dumps({"commands": commands})

    def test_rejects_missing_command_named_in_plan(self):
        errors = _validate_planned_slash_commands(
            {"main.py": "import discord\n"},
            self.plan(["/ping"]),
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("/ping", errors[0])

    def test_accepts_explicit_tree_command_name(self):
        source = (
            "import discord\n"
            "@bot.tree.command(name='ping')\n"
            "async def ping_handler(interaction):\n"
            "    pass\n"
        )
        self.assertEqual(
            _validate_planned_slash_commands(
                {"main.py": source},
                self.plan(["/ping"]),
            ),
            [],
        )

    def test_accepts_standalone_command_tree_variable(self):
        source = (
            "from discord import app_commands\n"
            "tree = app_commands.CommandTree(client)\n"
            "@tree.command(name='ping')\n"
            "async def ping(interaction):\n"
            "    pass\n"
        )
        self.assertEqual(
            _validate_planned_slash_commands(
                {"main.py": source},
                self.plan(["/ping"]),
            ),
            [],
        )

    def test_accepts_client_tree_command_used_by_real_generated_bots(self):
        source = (
            "from discord.ext import commands\n"
            "bot = commands.Bot(command_prefix='!', intents=None)\n"
            "@bot.tree.command(name='ping')\n"
            "async def ping(interaction):\n"
            "    pass\n"
        )
        self.assertEqual(
            _validate_planned_slash_commands(
                {"main.py": source},
                self.plan(["/ping"]),
            ),
            [],
        )

    def test_accepts_tree_command_using_function_name(self):
        source = (
            "import discord\n"
            "@bot.tree.command()\n"
            "async def ping(interaction):\n"
            "    pass\n"
        )
        self.assertEqual(
            _validate_planned_slash_commands(
                {"main.py": source},
                self.plan(["/ping"]),
            ),
            [],
        )

    def test_reports_every_missing_planned_command(self):
        errors = _validate_planned_slash_commands(
            {"main.py": "import discord\n"},
            self.plan(["/ping", "/help"]),
        )
        self.assertEqual(len(errors), 2)
        self.assertIn("/help", errors[0])
        self.assertIn("/ping", errors[1])

    def test_does_not_treat_acceptance_criteria_as_command_list(self):
        plan = json.dumps({
            "commands": [],
            "acceptance_criteria": ["/ping responds correctly"],
        })
        self.assertEqual(
            _validate_planned_slash_commands(
                {"main.py": "import discord\n"},
                plan,
            ),
            [],
        )

    def test_rejects_unparseable_source_when_commands_are_required(self):
        errors = _validate_planned_slash_commands(
            {"main.py": "async def ping(:\n"},
            self.plan(["/ping"]),
        )
        self.assertTrue(any("main.py" in error for error in errors))


if __name__ == "__main__":
    unittest.main()
