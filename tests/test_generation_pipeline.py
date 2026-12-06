"""Regression tests for the generation -> QA -> publish safety boundary."""
import ast
from pathlib import Path
import unittest


MAIN_PATH = Path(__file__).resolve().parents[1] / "main.py"


def _function(tree, name):
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError("Function not found: " + name)


def _calls_with_line(function_node, name):
    return sorted(
        node.lineno
        for node in ast.walk(function_node)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == name
    )


class GenerationPipelineSafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = MAIN_PATH.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source, filename=str(MAIN_PATH))

    def test_generation_runs_repair_validation_before_returning_files(self):
        function = _function(self.tree, "generate_software_project")
        repair_lines = _calls_with_line(function, "repair_project_until_valid")
        self.assertEqual(len(repair_lines), 1)
        return_lines = [
            node.lineno
            for node in ast.walk(function)
            if isinstance(node, ast.Return)
            and isinstance(node.value, ast.Name)
            and node.value.id == "files"
        ]
        self.assertTrue(return_lines)
        self.assertLess(repair_lines[0], min(return_lines))

    def test_generation_precedes_github_and_render_side_effects(self):
        function = _function(self.tree, "build_and_deploy_software_bot")
        generation = _calls_with_line(function, "generate_software_project")
        github_writes = _calls_with_line(function, "github_upsert_file")
        render_creates = _calls_with_line(function, "deploy_project_to_render")
        self.assertEqual(len(generation), 1)
        self.assertTrue(github_writes)
        self.assertEqual(len(render_creates), 1)
        self.assertLess(generation[0], min(github_writes))
        self.assertLess(max(github_writes), render_creates[0])

    def test_groq_retry_handles_retry_after_server_errors_and_413_floor(self):
        function = _function(self.tree, "_groq_request_unlocked")
        source = ast.get_source_segment(self.source, function)
        self.assertIn('response.headers.get("Retry-After")', source)
        self.assertIn('retry-after:', source)
        self.assertIn(r'http\s+5\d{2}', source)
        self.assertIn("GROQ_MIN_COMPLETION_TOKENS", source)
        self.assertIn("reduced_413_this_attempt", source)

    def test_generated_projects_never_receive_grox_groq_key(self):
        function = _function(self.tree, "build_and_deploy_software_bot")
        source = ast.get_source_segment(self.source, function)
        self.assertIn("GENERATED_GROQ_API_KEY", source)
        self.assertIn('render_env["GROQ_API_KEY"] = GENERATED_GROQ_API_KEY', source)
        self.assertNotIn('render_env["GROQ_API_KEY"] = GROQ_API_KEY', source)

    def test_groq_key_detection_ignores_docs_but_detects_environment_reads(self):
        function = _function(self.tree, "project_requires_groq_api_key")
        namespace = {"ast": ast}
        module = ast.Module(body=[function], type_ignores=[])
        exec(compile(module, "<groq-key-helper>", "exec"), namespace)
        check = namespace["project_requires_groq_api_key"]
        self.assertFalse(check({
            "main.py": "# GROQ_API_KEY is mentioned here\nprint('hello')",
            "README.md": "Set GROQ_API_KEY if needed",
        }))
        self.assertTrue(check({"main.py": "import os\nkey = os.getenv('GROQ_API_KEY')"}))
        self.assertTrue(check({"main.py": "import os\nkey = os.environ['GROQ_API_KEY']"}))
        self.assertTrue(check({
            "main.py": "from os import getenv as env\nkey = env('GROQ_API_KEY')"
        }))
        self.assertTrue(check({
            "main.py": "from os import environ as envs\nkey = envs['GROQ_API_KEY']"
        }))

    def test_discord_builder_token_fingerprint_prevents_reuse(self):
        import hashlib
        from types import SimpleNamespace
        fingerprint = hashlib.sha256(b"test-token").hexdigest()
        namespace = {
            "hashlib": hashlib,
            "orders": {
                1001: SimpleNamespace(order_id=1001, builder_token_fingerprint=fingerprint)
            },
        }
        functions = [
            _function(self.tree, "discord_token_fingerprint"),
            _function(self.tree, "builder_token_already_used"),
        ]
        exec(compile(ast.Module(body=functions, type_ignores=[]), "<token-guard>", "exec"), namespace)
        self.assertTrue(namespace["builder_token_already_used"]("test-token", current_order_id=1002))
        self.assertFalse(namespace["builder_token_already_used"]("test-token", current_order_id=1001))
        self.assertFalse(namespace["builder_token_already_used"]("different-token", current_order_id=1002))

    def test_generated_bot_never_uses_generic_database_url_fallback(self):
        assignment = next(
            node for node in self.tree.body
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "BOT2_DATABASE_URL" for target in node.targets)
        )
        source = ast.get_source_segment(self.source, assignment)
        self.assertIn('os.getenv("BOT2_DATABASE_URL")', source)
        self.assertNotIn('os.getenv("DATABASE_URL")', source)

    def test_builder_token_is_reserved_before_render_creation(self):
        function = _function(self.tree, "build_and_deploy_software_bot")
        fingerprint = _calls_with_line(function, "discord_token_fingerprint")
        render = _calls_with_line(function, "deploy_project_to_render")
        save = _calls_with_line(function, "save_order")
        self.assertTrue(fingerprint)
        self.assertTrue(render)
        self.assertLess(fingerprint[0], render[0])
        self.assertTrue(any(line < render[0] for line in save))

    def test_website_requests_are_not_sent_to_legacy_site_pipeline(self):
        function = _function(self.tree, "process_order")
        website_calls = [
            node for node in ast.walk(function)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "generate_test_and_fix_website"
        ]
        self.assertFalse(website_calls)
        source = ast.get_source_segment(self.source, function)
        self.assertIn('order.status = "UNSUPPORTED"', source)
        self.assertIn("Створення сайтів зараз вимкнене", source)

    def test_order_limit_is_reserved_before_background_task_scheduling(self):
        function = _function(self.tree, "on_message")
        lines = [
            node.lineno for node in ast.walk(function)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "create_task"
        ]
        self.assertEqual(len(lines), 1)
        source = ast.get_source_segment(self.source, function)
        self.assertLess(source.index("active_orders.add(message.id)"), source.index("asyncio.create_task"))
        self.assertLess(source.index("active_clients[message.author.id] ="), source.index("asyncio.create_task"))

    def test_process_order_does_not_double_count_reserved_order(self):
        function = _function(self.tree, "process_order")
        source = ast.get_source_segment(self.source, function)
        self.assertNotIn("active_orders.add", source)
        self.assertNotIn("active_clients.get(message.author.id, 0) + 1", source)

    def test_shutdown_awaits_order_tasks_before_database_close(self):
        function = _function(self.tree, "main")
        source = ast.get_source_segment(self.source, function)
        self.assertIn("pending_order_tasks", source)
        self.assertIn("asyncio.gather(*pending_order_tasks", source)
        self.assertLess(source.index("asyncio.gather(*pending_order_tasks"), source.index("await close_database()"))

    def test_existing_or_ambiguous_render_deploy_is_not_repeated(self):
        function = _function(self.tree, "build_and_deploy_software_bot")
        source = ast.get_source_segment(self.source, function)
        self.assertIn("order.render_service_id or order.deployment_url", source)
        self.assertIn("order.builder_token_fingerprint == discord_token_fingerprint", source)
        self.assertLess(
            source.index("order.builder_token_fingerprint == discord_token_fingerprint"),
            source.index("await deploy_project_to_render("),
        )

    def test_platform_detection_respects_explicit_telegram_exclusion(self):
        function = _function(self.tree, "detect_bot_platform")
        namespace = {"re": __import__("re"), "is_bot2_project": lambda task: False}
        exec(compile(ast.Module(body=[function], type_ignores=[]), "<platform-detection>", "exec"), namespace)
        detect = namespace["detect_bot_platform"]
        self.assertEqual(detect("Create a Discord bot, not Telegram"), "Discord")
        self.assertEqual(detect("Створи Discord-бота без Telegram"), "Discord")
        self.assertEqual(detect("Create a Telegram bot"), "Telegram")
        self.assertEqual(detect("Create a Discord and Telegram bot"), "Telegram")

    def test_generation_failure_is_not_caught_before_publish(self):
        function = _function(self.tree, "build_and_deploy_software_bot")
        parents = {
            child: parent
            for parent in ast.walk(function)
            for child in ast.iter_child_nodes(parent)
        }
        generation_calls = [
            node for node in ast.walk(function)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "generate_software_project"
        ]
        self.assertEqual(len(generation_calls), 1)
        ancestor = parents.get(generation_calls[0])
        while ancestor is not None:
            self.assertFalse(
                isinstance(ancestor, ast.Try),
                "Generation errors must propagate instead of continuing to publish.",
            )
            ancestor = parents.get(ancestor)


if __name__ == "__main__":
    unittest.main()
