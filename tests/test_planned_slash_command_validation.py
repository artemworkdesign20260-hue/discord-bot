import json
import unittest

from project_generation import _parse_technical_plan, _validate_planned_slash_commands


class PlannedSlashCommandValidationTests(unittest.TestCase):
    def plan(self, commands):
        return json.dumps({"commands": commands})

    def test_technical_plan_accepts_slash_command_name_with_description(self):
        plan = {
            "summary": "A Discord bot",
            "features": ["Commands"],
            "commands": ["/ping — Show latency"],
            "data_and_state": [],
            "integrations": [],
            "constraints": [],
            "implementation_steps": ["Register the command"],
            "acceptance_criteria": ["The command responds"],
        }
        normalized = json.loads(_parse_technical_plan(json.dumps(plan)))
        self.assertEqual(normalized["commands"], ["/ping — Show latency"])

    def test_technical_plan_rejects_command_without_slash_prefix(self):
        plan = {
            "summary": "A Discord bot",
            "features": ["Commands"],
            "commands": ["ping — Show latency"],
            "data_and_state": [],
            "integrations": [],
            "constraints": [],
            "implementation_steps": ["Register the command"],
            "acceptance_criteria": ["The command responds"],
        }
        with self.assertRaisesRegex(ValueError, "форматі /command"):
            _parse_technical_plan(json.dumps(plan))

    def test_rejects_missing_command_named_in_plan(self):
        errors = _validate_planned_slash_commands(
            {"main.py": "import discord\n"},
            self.plan(["/ping"]),
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("/ping", errors[0])

    def test_description_reference_does_not_create_an_extra_required_command(self):
        source = (
            "import discord\n"
            "@bot.tree.command(name='ping')\n"
            "async def ping(interaction):\n"
            "    pass\n"
        )
        self.assertEqual(
            _validate_planned_slash_commands(
                {"main.py": source},
                self.plan(["/ping — Use /help for more information"]),
            ),
            [],
        )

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

    def test_rejects_command_decorator_nested_inside_uninvoked_function(self):
        source = (
            "def register_later():\n"
            "    @bot.tree.command(name='ping')\n"
            "    async def ping(interaction):\n"
            "        pass\n"
        )
        errors = _validate_planned_slash_commands(
            {"main.py": source},
            self.plan(["/ping"]),
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("/ping", errors[0])

    def test_does_not_infer_function_name_when_explicit_name_is_dynamic(self):
        source = (
            "@bot.tree.command(name=command_name)\\n"
            "async def ping(interaction):\\n"
            "    pass\\n"
        )
        errors = _validate_planned_slash_commands(
            {"main.py": source},
            self.plan(["/ping"]),
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("/ping", errors[0])

    def test_does_not_infer_function_name_when_positional_name_is_dynamic(self):
        source = (
            "@bot.tree.command(command_name)\\n"
            "async def ping(interaction):\\n"
            "    pass\\n"
        )
        errors = _validate_planned_slash_commands(
            {"main.py": source},
            self.plan(["/ping"]),
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("/ping", errors[0])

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
